"""Telegram bot: send a YouTube link, pay a small Telegram Stars fee, get a summary.

Each user brings their own AI API key (Anthropic, Gemini, OpenRouter or OpenAI), so they pay
the model costs; the Stars fee is for the service.

Flow: link -> fetch captions (free check) -> invoice in XTR -> pre_checkout_query
(validated) -> successful_payment -> summary with the user's key -> reply. If anything
fails after payment, the stars are refunded automatically.

Audio: the summary is also read aloud (the user's OpenAI/Gemini key, else a local Piper
voice for +1 star), sent to the chat as an audio file and added to the user's private
podcast feed, served over HTTP by this same process.
"""

import asyncio
import html
import json
import logging
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

import aiohttp
from aiohttp import web
from cryptography.fernet import Fernet

import youtube
from db import DB
import tts
from providers import PROVIDERS, ProviderError, detect
from summarizer import header_html, split_message, summarize, to_html, to_speech

log = logging.getLogger("ytsum")


def _ids(name: str) -> set[int]:
    return {int(x) for x in os.environ.get(name, "").split(",") if x.strip()}


BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ADMINS = _ids("ADMIN_USER_IDS")              # free, plus /stats and /refund
ALLOWED = _ids("ALLOWED_USER_IDS")           # empty = anyone may use the bot
PRICE = int(os.environ.get("PRICE_STARS", "5"))                        # up to 1 hour
PRICE_EXTRA_HOUR = int(os.environ.get("PRICE_STARS_PER_EXTRA_HOUR", "0"))
MAX_HOURS = float(os.environ.get("MAX_DURATION_HOURS", "4"))
FREE_SUMMARIES = int(os.environ.get("FREE_SUMMARIES", "1"))           # per new user
SUPPORT = os.environ.get("SUPPORT_CONTACT", "the bot's owner")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CONCURRENCY = int(os.environ.get("CONCURRENCY", "3"))
AUDIO_STARS = int(os.environ.get("AUDIO_STARS", "1"))  # extra when the server's voice is used
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")  # public URL of the feeds
PORT = int(os.environ.get("PORT", "8080"))
AUDIO_DIR = DATA_DIR / "audio"
INVOICE_TTL = 24 * 3600

API = f"https://api.telegram.org/bot{BOT_TOKEN}"

LANG_NAMES = {
    "en": "English", "cs": "Czech", "sk": "Slovak", "de": "German", "fr": "French",
    "es": "Spanish", "it": "Italian", "pt": "Portuguese", "pl": "Polish", "uk": "Ukrainian",
    "ru": "Russian", "nl": "Dutch", "sv": "Swedish", "ja": "Japanese", "zh": "Chinese",
}


def price_for(duration: int) -> int:
    extra_hours = max(0, math.ceil(duration / 3600) - 1)
    return PRICE + extra_hours * PRICE_EXTRA_HOUR


def price_table() -> str:
    if PRICE_EXTRA_HOUR == 0:
        return f"{PRICE} ⭐ per summary"
    rows = [f"• up to 1 h: {PRICE} ⭐"]
    for h in range(2, math.ceil(MAX_HOURS) + 1):
        rows.append(f"• up to {h} h: {PRICE + (h - 1) * PRICE_EXTRA_HOUR} ⭐")
    return "\n".join(rows)


class Bot:
    def __init__(self, session: aiohttp.ClientSession, db: DB):
        self.s = session
        self.db = db
        self.sem = asyncio.Semaphore(CONCURRENCY)
        self.videos: dict[str, tuple[float, youtube.Video]] = {}  # transcript cache

    # ------------------------------------------------------------ telegram api

    async def call(self, method: str, **params):
        try:
            async with self.s.post(f"{API}/{method}", json=params) as r:
                data = await r.json()
        except Exception:
            log.exception("telegram %s failed", method)
            return None
        if not data.get("ok"):
            log.warning("telegram %s failed: %s", method, data.get("description"))
            return None
        return data.get("result")

    async def send_audio(self, chat_id: int, path: Path, title: str, performer: str,
                         duration: int, reply_to: int | None = None):
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("title", title[:64])
        form.add_field("performer", performer[:64] or "Summary")
        form.add_field("duration", str(duration))
        if reply_to:
            form.add_field("reply_parameters", json.dumps(
                {"message_id": reply_to, "allow_sending_without_reply": True}))
        form.add_field("audio", path.open("rb"), filename=f"{title[:60]}.mp3", content_type="audio/mpeg")
        try:
            async with self.s.post(f"{API}/sendAudio", data=form,
                                   timeout=aiohttp.ClientTimeout(total=300)) as r:
                data = await r.json()
        except Exception:
            log.exception("telegram sendAudio failed")
            return None
        if not data.get("ok"):
            log.warning("telegram sendAudio failed: %s", data.get("description"))
        return data.get("result")

    async def send(self, chat_id: int, text: str, reply_to: int | None = None, parse_html=False):
        p = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if parse_html:
            p["parse_mode"] = "HTML"
        if reply_to:
            p["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        return await self.call("sendMessage", **p)

    async def edit(self, chat_id: int, msg_id: int | None, text: str):
        if msg_id:
            await self.call("editMessageText", chat_id=chat_id, message_id=msg_id, text=text,
                            link_preview_options={"is_disabled": True})

    async def delete(self, chat_id: int, msg_id: int | None):
        if msg_id:
            await self.call("deleteMessage", chat_id=chat_id, message_id=msg_id)

    async def poll(self):
        offset = 0
        while True:
            try:
                async with self.s.get(
                        f"{API}/getUpdates",
                        params={"offset": offset, "timeout": 50,
                                "allowed_updates": '["message","pre_checkout_query"]'},
                        timeout=aiohttp.ClientTimeout(total=70)) as r:
                    data = await r.json()
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    if q := upd.get("pre_checkout_query"):
                        # must be answered within 10 s, so don't queue behind anything
                        asyncio.create_task(self.on_pre_checkout(q))
                    elif msg := upd.get("message"):
                        asyncio.create_task(self.on_message(msg))
            except Exception:
                log.exception("polling error")
                await asyncio.sleep(5)

    # ------------------------------------------------------------ messages

    async def on_message(self, msg: dict):
        try:
            await self._on_message(msg)
        except Exception:
            log.exception("error handling message")

    async def _on_message(self, msg: dict):
        if msg["chat"]["type"] != "private":
            return
        chat_id = msg["chat"]["id"]
        frm = msg.get("from", {})
        uid = frm.get("id")
        if sp := msg.get("successful_payment"):
            await self.on_paid(msg, sp)
            return

        text = (msg.get("text") or msg.get("caption") or "").strip()
        if ALLOWED and uid not in ALLOWED and uid not in ADMINS:
            log.info("ignoring user %s", uid)
            if text.startswith("/start"):
                await self.send(chat_id, f"This bot is invite-only for now. Your user id is {uid}.")
            return

        user = self.db.touch_user(uid, frm.get("username") or frm.get("first_name") or "")
        if found := detect(text):
            # never leave a key sitting in the chat history
            await self.delete(chat_id, msg["message_id"])
            await self.cmd_key(chat_id, uid, *found)
            return
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()

        if cmd in ("/start", "/help"):
            free_left = max(0, FREE_SUMMARIES - user["free_used"])
            free = ""
            if uid in ADMINS:
                free = "\n\nYou're an admin: your summaries are free. /stats, /refund <id>."
            elif free_left:
                free = ("\n\nYour next summary is free." if free_left == 1
                        else f"\n\nYour next {free_left} summaries are free.")
            if user["provider"]:
                keyline = f"Your key: {user['provider']}, model {user['model']} (/key, /model)."
            else:
                keyline = ("First, send me an API key of your own; the AI costs go to your account:\n"
                           "• Anthropic (Claude): console.anthropic.com → API keys\n"
                           "• Google Gemini: aistudio.google.com → Get API key (has a free tier)\n"
                           "• OpenRouter, one key for most models: openrouter.ai → Keys\n"
                           "• OpenAI (GPT): platform.openai.com → API keys\n"
                           "(A Claude or ChatGPT subscription doesn't include an API key; the API "
                           "is a separate pay-as-you-go account. Gemini is the free option.)\n"
                           "Just paste it here. I store it encrypted and delete your message.")
            if not user["audio"]:
                audio = "Audio versions are off (/audio on)."
            elif user["provider"] in tts.OWN_KEY_TTS:
                audio = f"Each summary also comes as audio, read with your {user['provider']} key."
            else:
                audio = (f"Each summary also comes as audio, read by the bot's own voice "
                         f"(+{AUDIO_STARS} ⭐; /audio off to skip). With an OpenAI or Gemini key "
                         "your key reads it instead, at no extra fee.")
            if BASE_URL:
                audio += " Listen in any podcast app with /feed."
            await self.send(chat_id,
                "Send me a YouTube link and I'll tell you what's in the video: a short summary, "
                "the key points and clickable timestamps.\n\n"
                f"{keyline}\n\n{audio}\n\n"
                f"Fee, paid with Telegram Stars: {price_table()}{free}\n\n"
                f"Summaries are written in {self.lang_name(self.lang_for(user, frm))}. "
                "Change it with /lang, e.g. /lang German.\n\n"
                "I read the video's captions, so videos without captions can't be summarized "
                "(you're told before paying). If something fails after you've paid, "
                "your stars are refunded automatically. Help: /paysupport")
        elif cmd == "/key":
            await self.send(chat_id,
                (f"Current key: {user['provider']} (model {user['model']}). " if user["provider"] else "No key set. ")
                + "To set one, paste an Anthropic (sk-ant-…), Gemini (AIza…), OpenRouter (sk-or-…) "
                  "or OpenAI (sk-…) API key as a message. /forgetkey deletes it.")
        elif cmd == "/forgetkey":
            self.db.forget_key(uid)
            await self.send(chat_id, "🗑 Your API key is deleted from the bot.")
        elif cmd == "/model":
            await self.cmd_model(chat_id, uid, user, arg)
        elif cmd == "/audio":
            await self.cmd_audio(chat_id, uid, user, arg)
        elif cmd == "/feed":
            await self.cmd_feed(chat_id, uid, arg)
        elif cmd == "/lang":
            await self.cmd_lang(chat_id, uid, user, frm, arg)
        elif cmd == "/paysupport":
            await self.send(chat_id,
                "Payment problem? If a summary failed after paying, you were refunded "
                f"automatically. For anything else contact {SUPPORT} and include the "
                "video link and roughly when you paid.")
        elif cmd == "/terms":
            await self.send(chat_id,
                "You pay a fee per summary in Telegram Stars; the AI model runs on your own API "
                "key, so its usage is billed by your provider. Your key is stored encrypted, used "
                "only for your own summaries, and deleted with /forgetkey. Summaries are generated "
                "by an AI model from the video's captions and can contain mistakes. If a summary "
                "can't be produced after payment, the stars are refunded automatically; otherwise "
                f"refunds are at the owner's discretion via /paysupport ({SUPPORT}).")
        elif cmd == "/stats" and uid in ADMINS:
            await self.cmd_stats(chat_id)
        elif cmd == "/refund" and uid in ADMINS:
            await self.cmd_refund(chat_id, arg)
        else:
            urls = youtube.URL_RE.findall(text)
            if not urls:
                await self.send(chat_id, "Send me a YouTube link. /help for details.")
                return
            for url in urls[:3]:
                await self.request(msg, user, url)

    def lang_for(self, user, frm: dict) -> str:
        return user["lang"] or (frm.get("language_code") or "en").split("-")[0]

    @staticmethod
    def lang_name(lang: str) -> str:
        return LANG_NAMES.get(lang.lower(), lang)

    async def cmd_lang(self, chat_id, uid, user, frm, arg):
        if not arg:
            await self.send(chat_id, f"Summaries are written in {self.lang_name(self.lang_for(user, frm))}.\n"
                                     "Set another with e.g. /lang Czech, or /lang auto to follow your Telegram language.")
            return
        if arg.lower() == "auto":
            self.db.set_lang(uid, None)
            lang = (frm.get("language_code") or "en").split("-")[0]
        else:
            lang = re.sub(r"[^\w \-]", "", arg)[:30].strip()
            if not lang:
                await self.send(chat_id, "Usage: /lang Czech")
                return
            self.db.set_lang(uid, lang)
        await self.send(chat_id, f"OK, summaries will be in {self.lang_name(lang)}.")

    async def cmd_key(self, chat_id, uid, provider, key):
        status = await self.send(chat_id, f"🔑 Checking your {provider.name} key…")
        try:
            model = await provider.check_key(key)
        except ProviderError as e:
            await self.edit(chat_id, status and status["message_id"], f"🚫 Key not saved: {e}.")
            return
        self.db.set_key(uid, provider.name, key, model)
        await self.edit(chat_id, status and status["message_id"],
                        f"✅ Saved your {provider.name} key (…{key[-4:]}), model {model}.\n"
                        f"Change the model with /model, e.g. /model {provider.examples.split(',')[0]}. "
                        "Now send me a YouTube link.")

    async def cmd_model(self, chat_id, uid, user, arg):
        provider = PROVIDERS.get(user["provider"] or "")
        key = self.db.api_key(user)
        if not provider or not key:
            await self.send(chat_id, "Set an API key first: paste it here as a message.")
            return
        if not arg:
            await self.send(chat_id, f"Model: {user['model']} ({provider.name}).\n"
                                     f"Change with /model <name>. Examples: {provider.examples}")
            return
        try:
            model = await provider.check_model(key, arg.split()[0])
        except ProviderError as e:
            await self.send(chat_id, f"🚫 {e}")
            return
        self.db.set_model(uid, model)
        await self.send(chat_id, f"OK, summaries will use {model}.")

    async def cmd_audio(self, chat_id, uid, user, arg):
        if arg.lower() in ("on", "off"):
            self.db.set_audio(uid, arg.lower() == "on")
            await self.send(chat_id, f"Audio versions are now {arg.lower()}.")
            return
        state = "on" if user["audio"] else "off"
        who = (f"read with your {user['provider']} key, no extra fee" if user["provider"] in tts.OWN_KEY_TTS
               else f"read by the bot's own voice for +{AUDIO_STARS} ⭐")
        await self.send(chat_id, f"Audio versions are {state} ({who}). Use /audio on or /audio off.")

    async def cmd_feed(self, chat_id, uid, arg):
        if not BASE_URL:
            await self.send(chat_id, "Podcast feeds aren't set up on this bot yet.")
            return
        reset = arg.lower() in ("new", "reset")
        url = f"{BASE_URL}/{self.db.feed_token(uid, reset=reset)}/feed.xml"
        await self.send(chat_id,
            ("🔄 New feed address; the old one no longer works.\n\n" if reset else "")
            + f"Your private podcast feed with all your audio summaries:\n{url}\n\n"
              "Add it in your podcast app via \"add by URL\" (Antenna, Pocket Casts, Overcast, "
              "Apple Podcasts…). Anyone with this link can listen; /feed new makes a new one.")

    async def cmd_stats(self, chat_id):
        s = self.db.stats()
        recent = "\n".join(
            f"{r['status']:<8} {r['price']}⭐ {r['name']} — {r['title'][:40]} [{r['id']}]"
            for r in self.db.recent_paid())
        await self.send(chat_id,
            f"Users: {s['users']} ({s['with_key']} with a key)\nSummaries: {s['done']} ({s['paid_done']} paid)\n"
            f"Stars earned: {s['stars']} ⭐\nRefunded: {s['refunded']}, failed: {s['failed']}\n\n"
            f"Recent payments:\n{recent or '(none)'}")

    async def cmd_refund(self, chat_id, arg):
        job = self.db.job(arg) or self.db.job_by_charge(arg) if arg else None
        if not job or not job["charge_id"]:
            await self.send(chat_id, "Usage: /refund <job id or charge id> (see /stats)")
            return
        if job["status"] == "refunded":
            await self.send(chat_id, "Already refunded.")
            return
        if await self.refund(job, "refunded by the bot's owner"):
            await self.send(chat_id, f"Refunded {job['price']} ⭐ to {job['user_id']}.")
        else:
            await self.send(chat_id, "Refund failed; see logs.")

    # ------------------------------------------------------------ request -> invoice

    async def get_video(self, url_or_id: str) -> youtube.Video:
        now = time.time()
        for k, (t, _) in list(self.videos.items()):
            if now - t > INVOICE_TTL:
                del self.videos[k]
        if url_or_id in self.videos:
            return self.videos[url_or_id][1]
        for wait in (15, 45, None):  # YouTube's bot check is usually lifted within a minute
            try:
                v = await asyncio.to_thread(youtube.fetch, url_or_id)
                break
            except youtube.BotCheck:
                if wait is None:
                    raise
                log.warning("YouTube bot check for %s; retrying in %ds", url_or_id, wait)
                await asyncio.sleep(wait)
        self.videos[v.id] = (now, v)
        return v

    async def request(self, msg: dict, user, url: str):
        chat_id, uid = msg["chat"]["id"], user["id"]
        if not user["provider"] or not self.db.api_key(user):
            await self.send(chat_id, "First send me your own AI API key (Anthropic, Gemini, "
                                     "OpenRouter or OpenAI); /start explains where to get one.",
                            reply_to=msg["message_id"])
            return
        status = await self.send(chat_id, "🔎 Checking the video…", reply_to=msg["message_id"])
        sid = status["message_id"] if status else None
        try:
            video = await self.get_video(url)
        except youtube.NoTranscript as e:
            await self.edit(chat_id, sid, f"🚫 {e} Nothing was charged.")
            return
        except youtube.BotCheck:
            log.error("YouTube bot check persisted for %s", url)
            await self.edit(chat_id, sid, "🚫 YouTube is temporarily refusing requests from this server "
                                          "(its anti-bot check). Please try again in a few minutes. "
                                          "Nothing was charged.")
            return
        except Exception as e:
            log.exception("fetch failed: %s", url)
            await self.edit(chat_id, sid, f"🚫 Couldn't load that video ({str(e)[:200]}). Nothing was charged.")
            return

        if video.duration > MAX_HOURS * 3600:
            await self.edit(chat_id, sid, f"🚫 That video is {youtube.fmt_ts(video.duration)} long; "
                                          f"the limit is {MAX_HOURS:g} hours.")
            return

        lang = self.lang_for(user, msg.get("from", {}))
        engine, audio_price = self.audio_plan(user, lang)
        jid = secrets.token_urlsafe(12)
        job = dict(id=jid, user_id=uid, chat_id=chat_id, msg_id=msg["message_id"],
                   video_id=video.id, url=video.url, title=video.title, channel=video.channel,
                   duration=video.duration, lang=lang,
                   provider=user["provider"], model=user["model"],
                   audio=int(engine is not None), tts=engine)

        free = uid in ADMINS or user["free_used"] < FREE_SUMMARIES
        if free:
            if uid not in ADMINS:
                self.db.use_free(uid)
            self.db.add_job(**job, price=0, status="paid")
            await self.delete(chat_id, sid)
            await self.run(self.db.job(jid))
            return

        price = price_for(video.duration)
        prices = [{"label": "Summary", "amount": price}]
        if audio_price:
            prices.append({"label": "Audio (bot's voice)", "amount": audio_price})
        self.db.add_job(**job, price=price + audio_price)
        mins = max(1, round(video.duration / 60))
        inv = await self.call(
            "sendInvoice", chat_id=chat_id,
            title="Video summary" + (" + audio" if engine else ""),
            description=f"{video.title[:150]} ({mins} min), summary in {self.lang_name(lang)} "
                        f"with {user['model']}"[:255],
            payload=jid, currency="XTR",
            prices=prices,
            reply_parameters={"message_id": msg["message_id"], "allow_sending_without_reply": True})
        if inv:
            await self.delete(chat_id, sid)
        else:
            self.db.update_job(jid, status="failed", error="sendInvoice failed")
            await self.edit(chat_id, sid, "🚫 Couldn't create the invoice, please try again later.")

    def audio_plan(self, user, lang: str) -> tuple[str | None, int]:
        """Which voice reads this user's summary, and the extra fee for it."""
        if not user["audio"]:
            return None, 0
        if user["provider"] in tts.OWN_KEY_TTS:
            return user["provider"], 0
        if tts.PIPER.voice_for(lang):
            return "piper", AUDIO_STARS
        return None, 0  # no local voice for this language

    # ------------------------------------------------------------ payments

    async def on_pre_checkout(self, q: dict):
        job = self.db.job(q.get("invoice_payload", ""))
        err = None
        if not job or job["user_id"] != q["from"]["id"]:
            err = "This invoice isn't valid. Send the link again."
        elif job["status"] != "pending":
            err = "This invoice has already been paid."
        elif time.time() - job["created"] > INVOICE_TTL:
            err = "This invoice has expired. Send the link again."
        elif q.get("currency") != "XTR" or q.get("total_amount") != job["price"]:
            err = "Price mismatch. Send the link again."
        if err:
            await self.call("answerPreCheckoutQuery", pre_checkout_query_id=q["id"], ok=False, error_message=err)
        else:
            await self.call("answerPreCheckoutQuery", pre_checkout_query_id=q["id"], ok=True)

    async def on_paid(self, msg: dict, sp: dict):
        charge = sp["telegram_payment_charge_id"]
        jid = sp.get("invoice_payload", "")
        job = self.db.job(jid)
        log.info("payment %s for job %s: %s XTR", charge, jid, sp.get("total_amount"))
        if not job or job["status"] != "pending":
            # shouldn't happen (pre-checkout guards it), but never keep stars we can't serve
            log.error("payment for unknown/non-pending job %s; refunding", jid)
            await self.call("refundStarPayment", user_id=msg["from"]["id"], telegram_payment_charge_id=charge)
            await self.send(msg["chat"]["id"], "Something went wrong with that payment, so it was refunded. Please send the link again.")
            return
        self.db.update_job(jid, status="paid", charge_id=charge)
        await self.run(self.db.job(jid))

    async def refund(self, job, reason: str) -> bool:
        ok = await self.call("refundStarPayment", user_id=job["user_id"],
                             telegram_payment_charge_id=job["charge_id"])
        if ok:
            self.db.update_job(job["id"], status="refunded", error=reason)
            await self.send(job["chat_id"], f"↩️ Refunded {job['price']} ⭐ for “{job['title']}” ({reason}).")
        else:
            log.error("REFUND FAILED for job %s charge %s", job["id"], job["charge_id"])
        return bool(ok)

    # ------------------------------------------------------------ summarizing

    async def run(self, job):
        chat_id = job["chat_id"]
        status = await self.send(chat_id, "✍️ Writing the summary…", reply_to=job["msg_id"])
        sid = status["message_id"] if status else None
        try:
            async with self.sem:
                cached = self.db.summary(job["video_id"], job["lang"], job["model"])
                if cached:
                    text, script = cached["text"], cached["script"]
                else:
                    user = self.db.user(job["user_id"])
                    key = self.db.api_key(user)
                    provider = PROVIDERS.get(job["provider"])
                    if not key or not provider or user["provider"] != job["provider"]:
                        raise ProviderError("your API key was removed or changed. Set it again and resend the link")
                    video = await self.get_video(job["video_id"])
                    s, script = await summarize(video, self.lang_name(job["lang"]), provider, key,
                                                job["model"], audio=bool(job["audio"]))
                    log.info("summarized %s with %s: %d in / %d out tokens",
                             video.id, s.model, s.input_tokens, s.output_tokens)
                    text = s.text
                    self.db.save_summary(video.id, job["lang"], job["model"], text,
                                         s.input_tokens, s.output_tokens, script)
            await self.deliver(job, text)
            self.db.update_job(job["id"], status="done")
            await self.delete(chat_id, sid)
        except Exception as e:
            if isinstance(e, youtube.BotCheck):
                reason = "YouTube is temporarily refusing requests from the server; try again in a few minutes"
            else:
                reason = str(e) if isinstance(e, (ProviderError, youtube.NoTranscript)) else "internal error"
            log.exception("job %s failed", job["id"])
            self.db.update_job(job["id"], status="failed", error=str(e)[:500])
            await self.edit(chat_id, sid, f"❌ Sorry, the summary failed: {reason}.")
            if job["charge_id"]:
                await self.refund(job, "summary failed")
            elif job["price"] == 0 and job["user_id"] not in ADMINS:
                self.db.c.execute("UPDATE users SET free_used=MAX(0, free_used-1) WHERE id=?", (job["user_id"],))
            return
        if job["audio"]:
            # the text is delivered and the job is done; audio is a separate, best-effort step
            await self.make_audio(self.db.job(job["id"]), script or to_speech(text))

    async def make_audio(self, job, script: str):
        chat_id = job["chat_id"]
        status = await self.send(chat_id, "🎧 Recording the audio version…")
        sid = status["message_id"] if status else None
        engine, note = job["tts"], ""
        try:
            if prev := self.db.existing_audio(job["video_id"], job["lang"], job["model"], engine):
                fname, dur, size = prev["audio_file"], prev["audio_duration"], prev["audio_size"]
            else:
                AUDIO_DIR.mkdir(parents=True, exist_ok=True)
                fname = f"{job['id']}.mp3"
                out = AUDIO_DIR / fname
                if engine in tts.OWN_KEY_TTS:
                    user = self.db.user(job["user_id"])
                    try:
                        key = self.db.api_key(user)
                        if not key or user["provider"] != engine:
                            raise ProviderError(f"your {engine} key was removed or changed")
                        await tts.OWN_KEY_TTS[engine].speak(script, job["lang"], out, key)
                    except ProviderError as e:
                        if not tts.PIPER.voice_for(job["lang"]):
                            raise
                        log.warning("job %s: %s TTS failed (%s), using piper", job["id"], engine, e)
                        note = f"\n(Your {engine} key couldn't make audio: {e}. Used the bot's voice instead.)"
                        engine = "piper"
                        await tts.PIPER.speak(script, job["lang"], out)
                else:
                    await tts.PIPER.speak(script, job["lang"], out)
                dur, size = tts.duration(out), out.stat().st_size
            self.db.update_job(job["id"], tts=engine, audio_file=fname, audio_duration=dur, audio_size=size)
            await self.delete(chat_id, sid)
            sent = await self.send_audio(chat_id, AUDIO_DIR / fname, job["title"], job["channel"] or "",
                                         dur, reply_to=job["msg_id"])
            if not sent:
                raise RuntimeError("couldn't upload the audio to Telegram")
            if note:
                await self.send(chat_id, note.strip())
        except Exception as e:
            reason = str(e) if isinstance(e, ProviderError) else "internal error"
            log.exception("audio for job %s failed", job["id"])
            await self.edit(chat_id, sid, f"⚠️ The audio version failed ({reason}). "
                                          "The text summary above is complete.")

    async def deliver(self, job, text: str):
        body = header_html(job["title"], job["url"], job["channel"] or "", job["duration"]) + "\n\n" + to_html(text, job["video_id"])
        reply_to = job["msg_id"]
        for part in split_message(body):
            if not await self.send(job["chat_id"], part, reply_to=reply_to, parse_html=True):
                # malformed HTML (shouldn't happen) -> send as plain text instead
                plain = html.unescape(re.sub(r"<[^>]+>", "", part))
                if not await self.send(job["chat_id"], plain, reply_to=reply_to):
                    raise RuntimeError("couldn't send the summary to Telegram")
            reply_to = None


# ---------------------------------------------------------------- podcast feed

def render_feed(user, items) -> str:
    tok = user["feed_token"]
    out = []
    for j in items:
        pub = format_datetime(datetime.fromtimestamp(j["updated"], timezone.utc))
        summary = re.sub(r"\*\*(.+?)\*\*", r"\1", j["summary"] or "")
        desc = f"{j['channel'] or ''}\n{j['url']}\n\n{summary}".strip()
        out.append(f"""    <item>
      <title>{escape(j['title'])}</title>
      <guid isPermaLink="false">ytsum:{escape(j['id'])}</guid>
      <link>{escape(j['url'])}</link>
      <pubDate>{pub}</pubDate>
      <description>{escape(desc)}</description>
      <itunes:author>{escape(j['channel'] or '')}</itunes:author>
      <itunes:duration>{j['audio_duration'] or 0}</itunes:duration>
      <itunes:image href="https://i.ytimg.com/vi/{escape(j['video_id'])}/hqdefault.jpg"/>
      <enclosure url="{BASE_URL}/{tok}/audio/{escape(j['id'])}.mp3" length="{j['audio_size'] or 0}" type="audio/mpeg"/>
    </item>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>Video summaries</title>
    <link>{BASE_URL}</link>
    <description>Audio summaries of YouTube videos, made by Smrz Bot on Telegram</description>
    <itunes:author>Smrz Bot</itunes:author>
    <itunes:block>Yes</itunes:block>
{chr(10).join(out)}
  </channel>
</rss>
"""


async def handle_feed(req: web.Request) -> web.Response:
    db = req.app["db"]
    user = db.user_by_feed(req.match_info["token"])
    if not user:
        raise web.HTTPNotFound()
    return web.Response(text=render_feed(user, db.feed_items(user["id"])),
                        content_type="application/rss+xml")


async def handle_audio(req: web.Request) -> web.StreamResponse:
    db = req.app["db"]
    user = db.user_by_feed(req.match_info["token"])
    job = db.job(req.match_info["jid"])
    if not user or not job or job["user_id"] != user["id"] or not job["audio_file"]:
        raise web.HTTPNotFound()
    path = AUDIO_DIR / Path(job["audio_file"]).name
    if not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Content-Type": "audio/mpeg"})  # handles Range requests


# ---------------------------------------------------------------- main

async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    db = DB(DATA_DIR / "bot.db", Fernet(os.environ["KEY_ENCRYPTION_SECRET"]))
    log.info("price %d⭐ + %d⭐/extra hour, max %gh, admins %s",
             PRICE, PRICE_EXTRA_HOUR, MAX_HOURS, sorted(ADMINS) or "none")

    try:
        await asyncio.to_thread(tts.PIPER.load_catalog)
    except Exception:
        log.exception("couldn't load the Piper voice list; local audio is off until restart")

    app = web.Application()
    app["db"] = db
    app.router.add_get("/{token}/feed.xml", handle_feed)
    app.router.add_get("/{token}/audio/{jid}.mp3", handle_audio)
    app.router.add_get("/healthz", lambda r: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("feeds served on :%d as %s", PORT, BASE_URL or "(BASE_URL not set)")

    async with aiohttp.ClientSession() as s:
        bot = Bot(s, db)
        await bot.call("setMyCommands", commands=[
            {"command": "start", "description": "How it works and prices"},
            {"command": "key", "description": "Your AI API key"},
            {"command": "model", "description": "Which model writes the summaries"},
            {"command": "lang", "description": "Language of the summaries"},
            {"command": "audio", "description": "Audio versions on or off"},
            {"command": "feed", "description": "Your podcast feed of audio summaries"},
            {"command": "forgetkey", "description": "Delete your API key"},
            {"command": "paysupport", "description": "Help with payments"},
            {"command": "terms", "description": "Terms"},
        ])
        for job in db.stuck_jobs():  # paid before a restart but never delivered
            log.warning("resuming job %s", job["id"])
            asyncio.create_task(bot.run(job))
        await bot.poll()


if __name__ == "__main__":
    asyncio.run(main())
