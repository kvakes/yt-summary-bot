"""Text-to-speech: the user's own OpenAI or Gemini key, or a local Piper voice.

Every engine ends with one MP3 file (mono, 64 kbit/s, which is plenty for speech).
"""

import asyncio
import base64
import json
import logging
import os
import re
import subprocess
import tempfile
import wave
from pathlib import Path

import aiohttp

from providers import TIMEOUT, ProviderError, _http_error

log = logging.getLogger("ytsum.tts")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
PIPER_DIR = DATA_DIR / "piper"
VOICES_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/voices.json"
QUALITY = {"high": 3, "medium": 2, "low": 1, "x_low": 0}

# Summary languages (as stored in jobs.lang: a code or a name) -> language code
LANG_CODES = {
    "english": "en", "czech": "cs", "slovak": "sk", "german": "de", "french": "fr",
    "spanish": "es", "italian": "it", "portuguese": "pt", "polish": "pl", "ukrainian": "uk",
    "russian": "ru", "dutch": "nl", "swedish": "sv", "čeština": "cs", "cesky": "cs",
    "deutsch": "de", "español": "es", "français": "fr",
}


def lang_code(lang: str) -> str:
    l = lang.strip().lower()
    return LANG_CODES.get(l, l.split("-")[0].split("_")[0])


def chunks(text: str, limit: int) -> list[str]:
    """Split on sentence ends so each piece fits an API's input limit."""
    out, cur = [], ""
    for sent in re.split(r"(?<=[.!?…])\s+", text.strip()):
        while len(sent) > limit:
            out.append(sent[:limit]); sent = sent[limit:]
        if cur and len(cur) + len(sent) + 1 > limit:
            out.append(cur); cur = ""
        cur = f"{cur} {sent}".strip()
    if cur:
        out.append(cur)
    return out


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def to_mp3(src_args: list[str], out: Path):
    ffmpeg(*src_args, "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k", str(out))


def duration(path: Path) -> int:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    try:
        return round(float(r.stdout.strip()))
    except ValueError:
        return 0


# ---------------------------------------------------------------- Piper (local)

class Piper:
    name = "piper"

    def __init__(self):
        self.voices: dict[str, str] = {}  # language code -> best voice name
        self.loaded = {}
        self.lock = asyncio.Lock()  # one synthesis at a time; it's CPU-bound

    def load_catalog(self):
        """Blocking. Pick the best-quality voice for each language."""
        PIPER_DIR.mkdir(parents=True, exist_ok=True)
        cat = PIPER_DIR / "voices.json"
        if not cat.exists():
            import urllib.request
            urllib.request.urlretrieve(VOICES_URL, cat)
        best = {}
        for name, v in sorted(json.loads(cat.read_text()).items()):
            fam = v["language"]["family"]
            score = (QUALITY.get(v["quality"], 0), v["language"]["code"] in ("en_US", "pt_BR", "es_ES"))
            if fam not in best or score > best[fam][0]:
                best[fam] = (score, name)
        self.voices = {fam: name for fam, (_, name) in best.items()}
        log.info("piper voices for %d languages", len(self.voices))

    def voice_for(self, lang: str) -> str | None:
        return self.voices.get(lang_code(lang))

    def _synth(self, text: str, voice: str, out: Path):
        from piper import PiperVoice
        from piper.download_voices import download_voice
        if voice not in self.loaded:
            if not (PIPER_DIR / f"{voice}.onnx").exists():
                download_voice(voice, PIPER_DIR)
            self.loaded[voice] = PiperVoice.load(str(PIPER_DIR / f"{voice}.onnx"))
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "a.wav"
            with wave.open(str(wav), "wb") as w:
                self.loaded[voice].synthesize_wav(text, w)
            to_mp3(["-i", str(wav)], out)

    async def speak(self, text: str, lang: str, out: Path, key=None):
        voice = self.voice_for(lang)
        if not voice:
            raise ProviderError(f"no local voice for {lang}")
        async with self.lock:
            await asyncio.to_thread(self._synth, text, voice, out)


# ---------------------------------------------------------------- OpenAI

class OpenAITTS:
    name = "OpenAI"
    model = os.environ.get("OPENAI_TTS_MODEL", "gpt-4o-mini-tts")
    voice = os.environ.get("OPENAI_TTS_VOICE", "alloy")
    base = "https://api.openai.com/v1"

    async def _pick_model(self, s, key) -> str:
        async with s.get(f"{self.base}/models", headers={"Authorization": f"Bearer {key}"}) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise _http_error("OpenAI", r.status, str((data.get("error") or {}).get("message", data)))
        models = [m for m in data.get("data", []) if "tts" in m["id"]]
        if any(m["id"] == self.model for m in models):
            return self.model
        if not models:
            raise ProviderError("your OpenAI key can't use any text-to-speech model")
        return max(models, key=lambda m: m.get("created", 0))["id"]

    async def speak(self, text: str, lang: str, out: Path, key: str):
        async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
            model = await self._pick_model(s, key)
            with tempfile.TemporaryDirectory() as tmp:
                parts = []
                for i, piece in enumerate(chunks(text, 2500)):
                    async with s.post(f"{self.base}/audio/speech",
                                      headers={"Authorization": f"Bearer {key}"},
                                      json={"model": model, "voice": self.voice, "input": piece,
                                            "response_format": "mp3"}) as r:
                        if r.status != 200:
                            data = await r.json(content_type=None)
                            raise _http_error("OpenAI", r.status, str((data.get("error") or {}).get("message", data)))
                        p = Path(tmp) / f"{i}.mp3"
                        p.write_bytes(await r.read())
                        parts.append(p)
                lst = Path(tmp) / "list.txt"
                lst.write_text("".join(f"file '{p}'\n" for p in parts))
                await asyncio.to_thread(to_mp3, ["-f", "concat", "-safe", "0", "-i", str(lst)], out)


# ---------------------------------------------------------------- Gemini

class GeminiTTS:
    name = "Gemini"
    model = os.environ.get("GEMINI_TTS_MODEL", "")  # empty: newest flash TTS model the key has
    voice = os.environ.get("GEMINI_TTS_VOICE", "Kore")
    base = "https://generativelanguage.googleapis.com/v1beta"

    async def _pick_model(self, s, key) -> str:
        async with s.get(f"{self.base}/models?pageSize=1000", headers={"x-goog-api-key": key}) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise _http_error("Gemini", r.status, str(data.get("error", {}).get("message", data)))
        names = [m["name"].removeprefix("models/") for m in data.get("models", []) if "tts" in m["name"]]
        if self.model in names:
            return self.model
        if not names:
            raise ProviderError("your Gemini key can't use any text-to-speech model")
        flash = [n for n in names if "flash" in n] or names
        return sorted(flash, key=lambda n: [int(x) for x in re.findall(r"\d+", n)])[-1]

    async def speak(self, text: str, lang: str, out: Path, key: str):
        async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
            model = await self._pick_model(s, key)
            pcm = bytearray()
            for piece in chunks(text, 3000):
                body = {"contents": [{"parts": [{"text": piece}]}],
                        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice}}}}}
                async with s.post(f"{self.base}/models/{model}:generateContent", json=body,
                                  headers={"x-goog-api-key": key}) as r:
                    data = await r.json(content_type=None)
                    if r.status != 200:
                        raise _http_error("Gemini", r.status, str(data.get("error", {}).get("message", data)))
                try:
                    part = next(p for p in data["candidates"][0]["content"]["parts"] if "inlineData" in p)
                except (KeyError, IndexError, StopIteration):
                    raise ProviderError("Gemini returned no audio")
                pcm += base64.b64decode(part["inlineData"]["data"])
            rate = 24000
            if m := re.search(r"rate=(\d+)", part["inlineData"].get("mimeType", "")):
                rate = int(m[1])
            with tempfile.TemporaryDirectory() as tmp:
                raw = Path(tmp) / "a.pcm"
                raw.write_bytes(pcm)
                await asyncio.to_thread(
                    to_mp3, ["-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", str(raw)], out)


PIPER = Piper()
OWN_KEY_TTS = {"OpenAI": OpenAITTS(), "Gemini": GeminiTTS()}  # providers whose key can speak
