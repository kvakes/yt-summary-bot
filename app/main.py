"""Telegram bot: send a YouTube link, pay a small Telegram Stars fee, get a summary.

Each user brings their own AI API key (Anthropic, Gemini, OpenRouter or OpenAI), so they pay
the model costs; the Stars fee is for the service.

Flow: link -> fetch captions (free check) -> invoice in XTR -> pre_checkout_query
(validated) -> successful_payment -> summary with the user's key -> reply. If anything
fails after payment, the stars are refunded automatically.
"""

import asyncio
import html
import logging
import math
import os
import re
import secrets
import time
from pathlib import Path

import aiohttp
from cryptography.fernet import Fernet

import youtube
from db import DB
from providers import PROVIDERS, ProviderError, detect
from summarizer import header_html, split_message, summarize, to_html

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
            await self.send(chat_id,
                "Send me a YouTube link and I'll tell you what's in the video: a short summary, "
                "the key points and clickable timestamps.\n\n"
                f"{keyline}\n\n"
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
        v = await asyncio.to_thread(youtube.fetch, url_or_id)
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
        except Exception as e:
            log.exception("fetch failed: %s", url)
            await self.edit(chat_id, sid, f"🚫 Couldn't load that video ({str(e)[:200]}). Nothing was charged.")
            return

        if video.duration > MAX_HOURS * 3600:
            await self.edit(chat_id, sid, f"🚫 That video is {youtube.fmt_ts(video.duration)} long; "
                                          f"the limit is {MAX_HOURS:g} hours.")
            return

        lang = self.lang_for(user, msg.get("from", {}))
        jid = secrets.token_urlsafe(12)
        job = dict(id=jid, user_id=uid, chat_id=chat_id, msg_id=msg["message_id"],
                   video_id=video.id, url=video.url, title=video.title,
                   duration=video.duration, lang=lang,
                   provider=user["provider"], model=user["model"])

        free = uid in ADMINS or user["free_used"] < FREE_SUMMARIES
        if free:
            if uid not in ADMINS:
                self.db.use_free(uid)
            self.db.add_job(**job, price=0, status="paid")
            await self.delete(chat_id, sid)
            await self.run(self.db.job(jid))
            return

        price = price_for(video.duration)
        self.db.add_job(**job, price=price)
        mins = max(1, round(video.duration / 60))
        inv = await self.call(
            "sendInvoice", chat_id=chat_id,
            title="Video summary",
            description=f"{video.title[:150]} ({mins} min), summary in {self.lang_name(lang)} "
                        f"with {user['model']}"[:255],
            payload=jid, currency="XTR",
            prices=[{"label": "Summary", "amount": price}],
            reply_parameters={"message_id": msg["message_id"], "allow_sending_without_reply": True})
        if inv:
            await self.delete(chat_id, sid)
        else:
            self.db.update_job(jid, status="failed", error="sendInvoice failed")
            await self.edit(chat_id, sid, "🚫 Couldn't create the invoice, please try again later.")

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
                text = self.db.summary(job["video_id"], job["lang"], job["model"])
                if text is None:
                    user = self.db.c.execute("SELECT * FROM users WHERE id=?", (job["user_id"],)).fetchone()
                    key = self.db.api_key(user)
                    provider = PROVIDERS.get(job["provider"])
                    if not key or not provider or user["provider"] != job["provider"]:
                        raise ProviderError("your API key was removed or changed. Set it again and resend the link")
                    video = await self.get_video(job["video_id"])
                    s = await summarize(video, self.lang_name(job["lang"]), provider, key, job["model"])
                    log.info("summarized %s with %s: %d in / %d out tokens",
                             video.id, s.model, s.input_tokens, s.output_tokens)
                    text = s.text
                    self.db.save_summary(video.id, job["lang"], job["model"], text, s.input_tokens, s.output_tokens)
            await self.deliver(job, text)
            self.db.update_job(job["id"], status="done")
            await self.delete(chat_id, sid)
        except Exception as e:
            reason = str(e) if isinstance(e, (ProviderError, youtube.NoTranscript)) else "internal error"
            log.exception("job %s failed", job["id"])
            self.db.update_job(job["id"], status="failed", error=str(e)[:500])
            await self.edit(chat_id, sid, f"❌ Sorry, the summary failed: {reason}.")
            if job["charge_id"]:
                await self.refund(job, "summary failed")
            elif job["price"] == 0 and job["user_id"] not in ADMINS:
                self.db.c.execute("UPDATE users SET free_used=MAX(0, free_used-1) WHERE id=?", (job["user_id"],))

    async def deliver(self, job, text: str):
        body = header_html(job["title"], job["url"], "", job["duration"]) + "\n\n" + to_html(text, job["video_id"])
        reply_to = job["msg_id"]
        for part in split_message(body):
            if not await self.send(job["chat_id"], part, reply_to=reply_to, parse_html=True):
                # malformed HTML (shouldn't happen) -> send as plain text instead
                plain = html.unescape(re.sub(r"<[^>]+>", "", part))
                if not await self.send(job["chat_id"], plain, reply_to=reply_to):
                    raise RuntimeError("couldn't send the summary to Telegram")
            reply_to = None


# ---------------------------------------------------------------- main

async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    db = DB(DATA_DIR / "bot.db", Fernet(os.environ["KEY_ENCRYPTION_SECRET"]))
    log.info("price %d⭐ + %d⭐/extra hour, max %gh, admins %s",
             PRICE, PRICE_EXTRA_HOUR, MAX_HOURS, sorted(ADMINS) or "none")

    async with aiohttp.ClientSession() as s:
        bot = Bot(s, db)
        await bot.call("setMyCommands", commands=[
            {"command": "start", "description": "How it works and prices"},
            {"command": "key", "description": "Your AI API key"},
            {"command": "model", "description": "Which model writes the summaries"},
            {"command": "lang", "description": "Language of the summaries"},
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
