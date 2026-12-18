"""Anthropic Messages API (streaming SSE) over httpx."""

from __future__ import annotations

from typing import AsyncIterator, Sequence

from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec

API_VERSION = "2023-06-01"


def build_payload(model: str, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
    system = "\n\n".join(m.content for m in messages if m.role == "system")
    convo: list[dict] = []
    for m in messages:
        if m.role == "system":
            continue
        convo.append({"role": m.role, "content": [{"type": "text", "text": m.content}]})
    if images:
        if not convo or convo[-1]["role"] != "user":
            convo.append({"role": "user", "content": []})
        blocks = []
        for f in images:
            if f.caption:  # Outskill fix (18 Dec 2026): names each image of a motion clip
                blocks.append({"type": "text", "text": f.caption})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": f.mime, "data": f.b64()}})
        # Images before the text of the last user turn, as Anthropic recommends.
        convo[-1]["content"] = blocks + convo[-1]["content"]
    payload = {"model": model, "max_tokens": max_tokens, "messages": convo, "stream": True}
    # Outskill fix: Claude Haiku 5.5 thinks by default, which adds ~2 s per turn for one-line commands
    # (measured with Freefall's own prompt: first command 2.74 s -> 0.88 s). Haiku 5.5 accepts this.
    if model.startswith("claude-haiku-5"):
        payload["thinking"] = {"type": "disabled"}
    if system:
        # Outskill fix (18 Dec 2026): the system prompt is the same on every turn of a task (and across
        # tasks), so it is cached: later turns read its ~1,660 tokens from Anthropic's prompt cache. Cache
        # reads bill at a tenth of the input price (Haiku 5.5: 3,059 full-price input tokens a turn -> 1,395);
        # the time to the first command measured the same with and without (A/B, 20 turns each). The
        # picture and the turn's context come after the breakpoint and are never cached.
        payload["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    return payload


class AnthropicProvider:
    supports_images = True
    # Outskill fix (18 Dec 2026): several images per request, measured (brain/motion.py).
    multi_image = True
    supports_audio_in = False

    def __init__(self, model: str, api_key: str | None, base_url: str):
        self.model = model
        self.name = f"anthropic:{model}"
        self._key = api_key
        self.base_url = base_url
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self._key:
            raise ProviderError("no Anthropic API key (set ANTHROPIC_API_KEY)")
        self.timing = StreamTiming()
        headers = {"x-api-key": self._key, "anthropic-version": API_VERSION, "content-type": "application/json"}
        payload = build_payload(self.model, messages, images, max_tokens)
        async for ev in sse_json(
            f"{self.base_url}/messages",
            headers=headers,
            payload=payload,
            timing=self.timing,
            base_url=self.base_url,
            model_spec=self.name,
        ):
            kind = ev.get("type")
            if kind == "content_block_delta":
                delta = ev.get("delta")
                if not isinstance(delta, dict):
                    raise ProviderError("Anthropic sent an invalid content block delta")
                if delta.get("type") != "text_delta":
                    continue
                text = delta.get("text")
                if not isinstance(text, str):
                    raise ProviderError("Anthropic sent an invalid content block delta")
                if text:
                    self.timing.mark_token()
                    yield text
            elif kind == "message_start":
                usage = ev.get("message", {}).get("usage", {})
                self.timing.input_tokens = usage.get("input_tokens")
                # Outskill fix (18 Dec 2026): input tokens read from the prompt cache (not in input_tokens).
                self.timing.cached_tokens = usage.get("cache_read_input_tokens")
            elif kind == "message_delta":
                self.timing.output_tokens = ev.get("usage", {}).get("output_tokens")
                if (ev.get("delta") or {}).get("stop_reason") == "max_tokens":
                    self.timing.truncated = True
            elif kind == "error":
                raise ProviderError(f"Anthropic error: {ev.get('error', {}).get('type', 'unknown')}")
            elif kind == "message_stop":
                self.timing.mark_done()
                return
        raise ProviderError("Anthropic stream ended before message_stop")


def create(model: str, config) -> AnthropicProvider:
    return AnthropicProvider(model, config.api_key("anthropic"), config.base_url("anthropic"))
