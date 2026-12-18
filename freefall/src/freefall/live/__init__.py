"""Live mode: one always-on realtime session (voice + screen) that acts
through Freefall line commands. See the Live mode section of the README."""

from __future__ import annotations

import importlib

from ..config import split_spec
from .agent import LIVE_PROMPT, TOOLS, LiveAgent
from .base import PER_MINUTE, PRICES, LiveBackend, LiveEvent, Usage
from .resolve import Found, ProviderGrounder, Resolver, match_ax

__all__ = [
    "LIVE_PROMPT",
    "TOOLS",
    "LiveAgent",
    "LiveBackend",
    "LiveEvent",
    "Usage",
    "PRICES",
    "PER_MINUTE",
    "Found",
    "ProviderGrounder",
    "Resolver",
    "match_ax",
    "make_backend",
    "fallbacks",
    "experimental",
    "DEFAULT_LIVE",
]

DEFAULT_LIVE = "gemini-live:gemini-live-1"
LIVE_VENDORS = {
    "gemini-live": "gemini",
    "gemini": "gemini",
    "gemini-duplex": "interactions",
    "openai-realtime": "openai",
    "realtime": "openai",
    "openai": "openai",
    "qwen": "qwen",
    "qwen-omni": "qwen",
    "dashscope": "qwen",
    "fake": "fake",
}


def make_backend(spec: str | None, config, **kw) -> LiveBackend:
    vendor, model = split_spec(spec or DEFAULT_LIVE)
    mod = LIVE_VENDORS.get(vendor)
    if mod is None:
        raise ValueError(f"unknown live provider {vendor!r}; known: {', '.join(sorted(LIVE_VENDORS))}")
    module = importlib.import_module(f"{__name__}.{mod}")
    return module.create(model, config, **kw)


# When the chosen Live model cannot connect (quota, model not served), the
# brain tries the next one from the same company and protocol family. Never
# another company: the app named this one to the user before Live started.
FALLBACKS: dict[tuple[str, str], tuple[str, ...]] = {
    ("gemini", "gemini-live-1"): ("gemini-live:gemini-4-live",),
    ("interactions", "gemini-live-duplex-1"): ("gemini-live:gemini-live-1", "gemini-live:gemini-4-live"),
}


def fallbacks(spec: str | None) -> tuple[str, ...]:
    """Specs to try, in order, after `spec` fails to connect."""
    vendor, model = split_spec(spec or DEFAULT_LIVE)
    return FALLBACKS.get((LIVE_VENDORS.get(vendor, ""), model), ())


# Outskill fix: Live protocols that do not act yet. On the Live Interactions
# protocol (gemini-duplex:, full duplex gemini-live-duplex-1) no function call
# arrived in 6 measured sessions (17 Dec 2026: 4 by the research probe, 2 raw
# ones with every server event logged): the server sent audio, transcripts,
# `step.*` events that only carry the screen frames back, and status updates,
# while the voice said "I just pressed left for you" or "I'll hit the left
# arrow" and nothing ran. Freefall's events and tool declarations follow the
# model's docs; the cause is not in the code we have. Such a model starts only
# when the brain's config sets live_experimental = true; otherwise live.start
# uses its fallback (gemini-live-1, same company) and says why on screen.
EXPERIMENTAL_VENDORS: dict[str, str] = {
    "interactions": "Full duplex Live (Gemini Live Interactions) is experimental: it sends no actions yet",
}


def experimental(spec: str | None) -> str | None:
    """Why `spec` is experimental, or None for a Live model that acts."""
    vendor, _ = split_spec(spec or DEFAULT_LIVE)
    return EXPERIMENTAL_VENDORS.get(LIVE_VENDORS.get(vendor, ""))
