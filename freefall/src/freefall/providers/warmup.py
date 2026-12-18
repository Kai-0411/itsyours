"""Outskill fix (18 Dec 2026): open the model servers' connections ahead of the first request.

A session calls connections() when it starts and when the user starts to talk. For the configured
planner, safety checker and speech-to-text, each https server this user has a key for gets one HEAD
request (_http.warm: no key, no prompt, no picture), so the first step of the next task finds DNS,
TCP and TLS done instead of paying ~0.1-0.2 s for them (measured 17 Dec 2026).
"""

from __future__ import annotations

import asyncio

from . import _http

# Planners with a local process of their own: Session.warm_provider starts it. Not built here.
OWN_WARM_UP = {"chatgpt", "codex"}


def urls(cfg) -> list[str]:
    """The https base URLs to open, in order: planner, safety checker, speech-to-text. A server on
    this computer, a spec without a key (no connection to a company the user does not use) and a
    spec that does not build are left out; a URL shared by two of them is listed once."""
    from ..audio.stt import make_stt
    from ..config import split_spec
    from ..decide import get_decider
    from . import get_provider

    found: list[str] = []
    for make, spec in ((get_provider, cfg.provider), (get_decider, cfg.decider), (make_stt, cfg.stt)):
        try:
            if split_spec(spec)[0] in OWN_WARM_UP:
                continue
            made = make(spec, cfg)
        except Exception:
            continue  # the first real request reports it, as before
        url = getattr(made, "base_url", "")
        keyed = any(getattr(made, a, None) for a in ("_key", "api_key"))
        if keyed and isinstance(url, str) and url.startswith("https://") and url not in found:
            found.append(url)
    return found


async def connections(cfg) -> list[str]:
    """Open every connection urls() names, at the same time. Returns the URLs tried."""
    found = urls(cfg)
    await asyncio.gather(*(_http.warm(u) for u in found), return_exceptions=True)
    return found
