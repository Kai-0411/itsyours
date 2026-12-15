"""MCP server wrapper integrating Freefall's local bridge with ItsYours settings and launcher."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from freefall.cli import serve_notes
from freefall.config import load_config
from freefall.mcp import Bridge, build as build_freefall_mcp
from freefall.redact import remember_env
from freefall.server import socket_path

from .settings_store import (
    KEY_ACCOUNTS,
    AppSettings,
    SettingsStore,
    default_freefall_env_path,
    provider_spec,
)


def _read_dotenv_keys(env_path: Path) -> dict[str, str]:
    if not env_path.exists():
        return {}
    try:
        from dotenv import dotenv_values

        raw = dotenv_values(env_path)
    except Exception:
        return {}
    return {
        k: v.strip()
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
    }


def seed_runtime_env(
    store: SettingsStore | None = None,
    env_path: Path | None = None,
) -> tuple[AppSettings, list[str]]:
    """Populate process env in-memory from ItsYours DPAPI vault and .env without touching disk."""
    store = store or SettingsStore()
    settings = store.load_settings()

    # Load DPAPI keys first, then fill unset keys from freefall/.env.
    vault_keys = store.vault._read_all()
    dotenv_keys = _read_dotenv_keys(env_path or default_freefall_env_path())
    for k, v in {**dotenv_keys, **vault_keys}.items():
        if k in KEY_ACCOUNTS and v:
            remember_env(k)
            os.environ.setdefault(k, v)

    spec = provider_spec(settings.provider, settings.model)
    os.environ.setdefault("FREEFALL_PROVIDER", spec)
    if settings.live_provider:
        os.environ.setdefault("FREEFALL_LIVE_PROVIDER", settings.live_provider)
    stt_spec = "whisper-local" if settings.voice_local else "openai:gpt-4o-mini-transcribe"
    os.environ.setdefault("FREEFALL_STT", stt_spec)
    if settings.voice_language:
        os.environ.setdefault("FREEFALL_STT_LANGUAGE", settings.voice_language)

    # Match BrainRunner/serve_notes decider fallback when e.g. OPENAI_API_KEY is unset.
    if "FREEFALL_DECIDER" not in os.environ:
        cfg = load_config(overrides={"provider": spec, "decider": settings.decider, "stt": stt_spec})
        serve_notes(cfg)
        os.environ["FREEFALL_DECIDER"] = cfg.decider

    configured = sorted(k for k in KEY_ACCOUNTS if (os.environ.get(k) or "").strip())
    return settings, configured


class ItsYoursBridge(Bridge):
    """Freefall MCP Bridge with lightweight Windows app/brain probing."""

    async def probe(self) -> dict[str, Any]:
        port = int(os.getenv("FREEFALL_PORT", "8765"))
        path = socket_path(port)
        conn = await self._open_windows(path) if sys.platform == "win32" else None
        if conn is None:
            return {"brain_listening": False, "app_connected": False, "tasks_count": 0}
        reader, writer, token = conn
        try:
            req: dict[str, Any] = {"op": "tasks"}
            if token is not None:
                req["token"] = token
            writer.write(json.dumps(req).encode() + b"\n")
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), 2.0)
            resp = json.loads(raw)
        except Exception:
            return {"brain_listening": False, "app_connected": False, "tasks_count": 0}
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        if resp.get("offline"):
            return {"brain_listening": True, "app_connected": False, "tasks_count": 0}
        if "value" in resp:
            tasks = resp["value"] if isinstance(resp["value"], list) else []
            return {"brain_listening": True, "app_connected": True, "tasks_count": len(tasks)}
        return {"brain_listening": True, "app_connected": False, "tasks_count": 0}


def build_mcp(
    store: SettingsStore | None = None,
    env_path: Path | None = None,
    bridge: ItsYoursBridge | None = None,
):
    """Create FastMCP instance combining upstream Freefall tools with ItsYours helpers."""
    store = store or SettingsStore()
    settings, configured_keys = seed_runtime_env(store, env_path)
    bridge = bridge or ItsYoursBridge()
    server = build_freefall_mcp(bridge=bridge)

    @server.tool()
    async def itsyours_status() -> dict[str, Any]:
        """Inspect whether the ItsYours Windows overlay/tray app and Freefall brain are connected."""
        live_settings = store.load_settings()
        live_keys = sorted(
            {
                *configured_keys,
                *store.vault._read_all().keys(),
                *(k for k in KEY_ACCOUNTS if (os.environ.get(k) or "").strip()),
            }
        )
        state = await bridge.probe()
        return {
            **state,
            "mode": live_settings.effective_mode(),
            "provider": provider_spec(live_settings.provider, live_settings.model),
            "live_provider": live_settings.live_provider,
            "decider": os.environ.get("FREEFALL_DECIDER", live_settings.decider),
            "voice_local": live_settings.voice_local,
            "drive_consent": bool(live_settings.drive_consent),
            "configured_key_names": live_keys,
        }

    @server.tool()
    async def itsyours_launch_app(show_popover: bool = False, wait_seconds: float = 8.0) -> dict[str, Any]:
        """Launch the ItsYours Windows tray and transparent overlay app if not already connected."""
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            popen_kwargs["close_fds"] = True

        state = await bridge.probe()
        if state["app_connected"]:
            if show_popover:
                subprocess.Popen([sys.executable, "-m", "itsyours", "--show-popover"], **popen_kwargs)
            return {
                "launched": False,
                "already_running": True,
                "connected": True,
                "show_popover": show_popover,
                "mode": store.load_settings().effective_mode(),
            }

        cmd = [sys.executable, "-m", "itsyours"]
        if show_popover:
            cmd.append("--show-popover")
        proc = subprocess.Popen(cmd, **popen_kwargs)
        deadline = time.monotonic() + max(0.5, min(15.0, float(wait_seconds)))
        connected = False
        while time.monotonic() < deadline:
            state = await bridge.probe()
            if state["app_connected"]:
                connected = True
                break
            await asyncio.sleep(0.25)

        return {
            "launched": True,
            "already_running": False,
            "connected": connected,
            "pid": proc.pid,
            "show_popover": show_popover,
            "mode": store.load_settings().effective_mode(),
        }

    return server


def main() -> int:
    build_mcp().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
