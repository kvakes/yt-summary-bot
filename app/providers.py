"""The AI providers a user can bring their own key for: Anthropic, Google Gemini, OpenRouter.

Each provider can: recognise its keys, check a key, check a model name, and run one
system + user prompt, returning text and token counts. Errors come back as ProviderError
with a message that is safe to show to the user.
"""

import os
import re
from dataclasses import dataclass

import aiohttp
import anthropic

TIMEOUT = aiohttp.ClientTimeout(total=600)


class ProviderError(Exception):
    """Message is shown to the user."""


@dataclass
class Result:
    text: str
    model: str
    input_tokens: int
    output_tokens: int


def _http_error(provider: str, status: int, detail: str) -> ProviderError:
    d = detail.lower()
    if status in (401, 403) or "api key not valid" in d or "api_key_invalid" in d:
        return ProviderError(f"your {provider} API key was rejected. Set a new one with /key")
    if status == 402 or "credit" in d or "billing" in d or "insufficient" in d:
        return ProviderError(f"your {provider} account is out of credit")
    if status == 429 or "quota" in d or "rate limit" in d:
        return ProviderError(f"your {provider} account hit a rate or quota limit; try again later")
    if status == 404 or "not found" in d or "model" in d and "invalid" in d:
        return ProviderError(f"the model isn't available for your {provider} key; pick another with /model")
    return ProviderError(f"{provider} returned an error ({status}): {detail[:200]}")


# ---------------------------------------------------------------- Anthropic

class Anthropic:
    name = "Anthropic"
    key_re = re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")
    default_model = os.environ.get("ANTHROPIC_DEFAULT_MODEL", "claude-opus-5-5")
    examples = "claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5"
    # models that accept output_config.effort and the server-side refusal fallback
    _modern = ("claude-opus-5", "claude-sonnet-5-5", "claude-fable-5")

    @staticmethod
    def _client(key):
        return anthropic.AsyncAnthropic(api_key=key, max_retries=2)

    async def check_key(self, key: str) -> str:
        try:
            await self._client(key).models.list(limit=1)
        except anthropic.APIStatusError as e:
            raise _http_error(self.name, e.status_code, e.message)
        except anthropic.APIConnectionError:
            raise ProviderError("couldn't reach Anthropic")
        return self.default_model

    async def check_model(self, key: str, model: str) -> str:
        try:
            m = await self._client(key).models.retrieve(model)
        except anthropic.NotFoundError:
            raise ProviderError(f"Anthropic has no model called {model}. Examples: {self.examples}")
        except anthropic.APIStatusError as e:
            raise _http_error(self.name, e.status_code, e.message)
        return m.id

    async def run(self, key: str, model: str, system: str, user: str) -> Result:
        params = dict(model=model, max_tokens=16000, system=system,
                      messages=[{"role": "user", "content": user}])
        modern = model.startswith(self._modern)
        if modern or model.startswith("claude-haiku-5"):
            params["output_config"] = {"effort": os.environ.get("CLAUDE_EFFORT", "medium")}
        try:
            if modern:
                resp = await self._client(key).beta.messages.create(
                    **params, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            else:
                resp = await self._client(key).messages.create(**params)
        except anthropic.APIStatusError as e:
            raise _http_error(self.name, e.status_code, e.message)
        except anthropic.APIConnectionError:
            raise ProviderError("couldn't reach Anthropic")
        if resp.stop_reason == "refusal":
            raise ProviderError("the model declined to summarize this video")
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return Result(text, resp.model, resp.usage.input_tokens, resp.usage.output_tokens)


# ---------------------------------------------------------------- Google Gemini

class Gemini:
    name = "Gemini"
    key_re = re.compile(r"AIza[0-9A-Za-z_\-]{35}")
    default_model = os.environ.get("GEMINI_DEFAULT_MODEL", "gemini-flash-latest")
    examples = "gemini-flash-latest, gemini-pro-latest"
    base = "https://generativelanguage.googleapis.com/v1beta"

    async def _get(self, s, key, path):
        async with s.get(f"{self.base}/{path}", headers={"x-goog-api-key": key}) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise _http_error(self.name, r.status, str(data.get("error", {}).get("message", data)))
            return data

    async def _models(self, key) -> list[str]:
        names, token = [], ""
        async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
            for _ in range(10):
                data = await self._get(s, key, f"models?pageSize=1000&pageToken={token}")
                names += [m["name"].removeprefix("models/") for m in data.get("models", [])
                          if "generateContent" in m.get("supportedGenerationMethods", [])]
                token = data.get("nextPageToken")
                if not token:
                    break
        return names

    async def check_key(self, key: str) -> str:
        names = await self._models(key)
        if self.default_model in names:
            return self.default_model
        # otherwise the newest plain "flash" text model
        flash = [n for n in names if re.fullmatch(r"gemini-[\d.]+-flash", n)]
        flash.sort(key=lambda n: [int(x) for x in re.findall(r"\d+", n)])
        if flash:
            return flash[-1]
        if names:
            return names[0]
        raise ProviderError("your Gemini key works but can't use any text models")

    async def check_model(self, key: str, model: str) -> str:
        model = model.removeprefix("models/")
        if model not in await self._models(key):
            raise ProviderError(f"Gemini has no model called {model} for your key. Examples: {self.examples}")
        return model

    async def run(self, key: str, model: str, system: str, user: str) -> Result:
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"maxOutputTokens": 16000},
        }
        try:
            async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
                async with s.post(f"{self.base}/models/{model}:generateContent", json=body,
                                  headers={"x-goog-api-key": key}) as r:
                    data = await r.json(content_type=None)
                    if r.status != 200:
                        raise _http_error(self.name, r.status, str(data.get("error", {}).get("message", data)))
        except aiohttp.ClientError:
            raise ProviderError("couldn't reach Gemini")
        if block := data.get("promptFeedback", {}).get("blockReason"):
            raise ProviderError(f"Gemini blocked the request ({block})")
        cands = data.get("candidates") or []
        if not cands:
            raise ProviderError("Gemini returned no answer")
        parts = cands[0].get("content", {}).get("parts", [])
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        if not text:
            raise ProviderError(f"Gemini returned an empty answer ({cands[0].get('finishReason')})")
        u = data.get("usageMetadata", {})
        return Result(text, model, u.get("promptTokenCount", 0),
                      u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0))


# ---------------------------------------------------------------- OpenRouter

class OpenRouter:
    name = "OpenRouter"
    key_re = re.compile(r"sk-or-[A-Za-z0-9_\-]{20,}")
    default_model = os.environ.get("OPENROUTER_DEFAULT_MODEL", "anthropic/claude-opus-5.5")
    examples = "anthropic/claude-opus-5.5, anthropic/claude-sonnet-5.5, google/gemini-3.8-flash (full list: openrouter.ai/models)"
    base = "https://openrouter.ai/api/v1"

    def _h(self, key):
        return {"Authorization": f"Bearer {key}", "X-Title": "YouTube summary bot"}

    async def check_key(self, key: str) -> str:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
            async with s.get(f"{self.base}/key", headers=self._h(key)) as r:
                if r.status != 200:
                    data = await r.json(content_type=None)
                    raise _http_error(self.name, r.status, str(data.get("error", {}).get("message", data)))
        return self.default_model

    async def check_model(self, key: str, model: str) -> str:
        async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
            async with s.get(f"{self.base}/models") as r:
                ids = {m["id"] for m in (await r.json(content_type=None)).get("data", [])}
        if model not in ids:
            raise ProviderError(f"OpenRouter has no model called {model}. Examples: {self.examples}")
        return model

    async def run(self, key: str, model: str, system: str, user: str) -> Result:
        body = {"model": model, "max_tokens": 16000,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        try:
            async with aiohttp.ClientSession(timeout=TIMEOUT) as s:
                async with s.post(f"{self.base}/chat/completions", json=body, headers=self._h(key)) as r:
                    data = await r.json(content_type=None)
                    status = r.status
        except aiohttp.ClientError:
            raise ProviderError("couldn't reach OpenRouter")
        if status != 200 or "error" in data:
            err = data.get("error", {})
            raise _http_error(self.name, err.get("code", status) if isinstance(err.get("code"), int) else status,
                              str(err.get("message", data)))
        choice = (data.get("choices") or [{}])[0]
        text = ((choice.get("message") or {}).get("content") or "").strip()
        if not text:
            raise ProviderError(f"OpenRouter returned an empty answer ({choice.get('finish_reason')})")
        u = data.get("usage") or {}
        return Result(text, data.get("model", model), u.get("prompt_tokens", 0), u.get("completion_tokens", 0))


PROVIDERS = {p.name: p for p in (Anthropic(), Gemini(), OpenRouter())}


def detect(text: str):
    """Find an API key in a message. Returns (provider, key) or None."""
    for p in PROVIDERS.values():
        if m := p.key_re.search(text):
            return p, m[0]
    return None
