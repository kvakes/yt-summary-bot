"""Fetch a YouTube video's metadata and transcript (from captions) with yt-dlp."""

import json
import re
from dataclasses import dataclass

import yt_dlp

URL_RE = re.compile(r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/\S+")


class NoTranscript(Exception):
    """The video has no captions we can use."""


class BotCheck(Exception):
    """YouTube asked us to sign in to prove we're not a bot (IP-based, usually temporary)."""


@dataclass
class Video:
    id: str
    title: str
    channel: str
    duration: int  # seconds
    url: str
    language: str  # caption track used
    transcript: str  # "[m:ss] text" lines


def fmt_ts(seconds: int) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _pick_track(info: dict) -> tuple[str, list[dict]] | None:
    """Prefer human captions in the video's language, then YouTube's
    auto-captions in the original language, then anything sensible."""
    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    lang = (info.get("language") or "").split("-")[0]

    def json3(tracks):
        return [f for f in tracks if f.get("ext") == "json3"]

    if lang:
        for k, v in manual.items():
            if k.split("-")[0] == lang and json3(v):
                return k, json3(v)
    for k, v in auto.items():
        if k.endswith("-orig") and json3(v):
            return k.removesuffix("-orig"), json3(v)
    if lang and lang in auto and json3(auto[lang]):
        return lang, json3(auto[lang])
    for k, v in manual.items():
        if k != "live_chat" and json3(v):
            return k, json3(v)
    return None


def _json3_to_text(data: dict, chunk_s: int = 30) -> str:
    """Collapse caption events into ~30-second lines prefixed with a timestamp."""
    lines, buf, start = [], [], None
    for ev in data.get("events", []):
        segs = ev.get("segs")
        if not segs:
            continue
        text = "".join(s.get("utf8", "") for s in segs).replace("\n", " ").strip()
        if not text:
            continue
        t = ev.get("tStartMs", 0) // 1000
        if start is None:
            start = t
        elif t - start >= chunk_s:
            lines.append(f"[{fmt_ts(start)}] {' '.join(buf)}")
            buf, start = [], t
        buf.append(text)
    if buf:
        lines.append(f"[{fmt_ts(start)}] {' '.join(buf)}")
    return re.sub(r"[ \t]+", " ", "\n".join(lines))


def fetch(url: str) -> Video:
    """Blocking. Raises NoTranscript if the video has no usable captions."""
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
            "extract_flat": "in_playlist"}
    with yt_dlp.YoutubeDL(opts) as ydl:
        try:
            info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError as e:
            if "not a bot" in str(e) or "Sign in to confirm" in str(e):
                raise BotCheck() from e
            raise
        if info.get("_type") == "playlist":
            raise NoTranscript("That's a playlist; send a link to a single video.")
        if info.get("is_live"):
            raise NoTranscript("Live streams can't be summarized until they've ended.")
        track = _pick_track(info)
        if not track:
            raise NoTranscript("This video has no captions, so I can't read what's said in it.")
        lang, formats = track
        data = json.loads(ydl.urlopen(formats[0]["url"]).read())
    transcript = _json3_to_text(data)
    if len(transcript) < 200:
        raise NoTranscript("The captions for this video are (almost) empty.")
    return Video(
        id=info["id"],
        title=info.get("title") or info["id"],
        channel=info.get("channel") or info.get("uploader") or "",
        duration=int(info.get("duration") or 0),
        url=f"https://youtu.be/{info['id']}",
        language=lang,
        transcript=transcript,
    )
