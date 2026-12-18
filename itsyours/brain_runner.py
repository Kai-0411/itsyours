"""Local `freefall serve` subprocess lifecycle manager for ItsYours."""

from __future__ import annotations

import os
import secrets as _secrets
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from urllib.parse import urlparse

from .settings_store import AppSettings, KeyVault, provider_for, provider_spec, redact_secrets
from freefall.server import OWNER_TOKEN_ENV

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def parse_local_endpoint(url: str) -> tuple[str, int] | None:
    """Return ``(host, port)`` if ``url`` is a loopback WebSocket brain URL, else ``None``."""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("ws", "wss") or not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if host not in LOOPBACK_HOSTS:
        return None
    try:
        port = parsed.port or 8765
    except ValueError:
        return None
    if not (1 <= port <= 65535):
        return None
    return ("127.0.0.1" if host == "localhost" else host, port)


def is_port_open(host: str, port: int, timeout_s: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def build_child_env(
    base_env: dict[str, str],
    keys: dict[str, str],
    settings: AppSettings,
) -> dict[str, str]:
    """Build subprocess environment passing keys in-memory only (never disk/CLI)."""
    env = dict(base_env)
    supplied = {k: v for k, v in keys.items() if v}
    env.update(supplied)
    env["FREEFALL_APP_KEYS"] = ",".join(sorted(supplied))
    env["FREEFALL_EXIT_WITH_APP"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    if settings.live_provider:
        env["FREEFALL_LIVE_PROVIDER"] = settings.live_provider
    return env


def stt_spec_for(settings: AppSettings, env: dict[str, str]) -> str:
    """Pick the speech-to-text backend matching the active provider/keys."""
    if settings.voice_local:
        return "whisper-local"
    custom = (getattr(settings, "stt_model", "") or "").strip()
    if custom and custom.lower() != "auto":
        return custom
    vendor = provider_for(settings.provider).vendor
    if vendor == "gemini" or (env.get("GEMINI_API_KEY") and not env.get("OPENAI_API_KEY")):
        return "gemini:gemini-3.5-flash-lite"
    if vendor == "deepseek" or (env.get("DEEPSEEK_API_KEY") and not env.get("OPENAI_API_KEY")):
        return "deepseek:asr"
    return "openai:gpt-4o-mini-transcribe"


class BrainRunner:
    """Spawns and stops a local loopback `freefall serve` child process."""

    def __init__(self, vault: KeyVault) -> None:
        self.vault = vault
        self._proc: subprocess.Popen[bytes] | None = None
        self._managed_endpoint: tuple[str, int] | None = None
        self.owner_token: str | None = None
        self._last_fingerprint: tuple[tuple[str, str], ...] = ()
        self._logs: deque[str] = deque(maxlen=200)
        self._lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    @property
    def recent_logs(self) -> list[str]:
        with self._lock:
            return list(self._logs)

    def ensure_running(self, settings: AppSettings) -> tuple[bool, str | None]:
        """Ensure a local brain is listening if `auto_start_brain` is enabled.

        Returns ``(started_by_us, note_or_error)``.
        """
        endpoint = parse_local_endpoint(settings.brain_url)
        if endpoint is None:
            return False, None
        host, port = endpoint
        if self.is_running and self._managed_endpoint == endpoint:
            return True, None
        if is_port_open(host, port):
            return False, f"Using the brain already running at ws://{host}:{port}/v1/session."
        if not settings.auto_start_brain:
            return False, None
        return self._spawn(host, port, settings)

    def restart_if_managed(self, settings: AppSettings) -> tuple[bool, str | None]:
        if not self.is_running:
            return self.ensure_running(settings)
        self.stop()
        return self.ensure_running(settings)

    def _spawn(self, host: str, port: int, settings: AppSettings) -> tuple[bool, str | None]:
        self.stop()
        keys = self.vault.all_keys()
        env = build_child_env(os.environ, keys, settings)
        self.owner_token = _secrets.token_hex(32)
        env[OWNER_TOKEN_ENV] = self.owner_token
        spec = provider_spec(settings.provider, settings.model)
        if settings.provider.strip().lower() == "gemini":
            env["FREEFALL_GROUNDER"] = f"gemini-computer-use:{(settings.model or 'gemini-3.5-flash').strip()}"
        else:
            env["FREEFALL_GROUNDER"] = spec
        stt_spec = stt_spec_for(settings, env)
        cmd = [
            sys.executable,
            "-m",
            "freefall.cli",
            "serve",
            "--host",
            host,
            "--port",
            str(port),
            "--provider",
            spec,
            "--decider",
            settings.decider,
            "--stt",
            stt_spec,
        ]
        if settings.voice_language:
            cmd.extend(["--stt-language", settings.voice_language])
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=creationflags,
            )
        except OSError as exc:
            return False, f"Could not start freefall brain: {exc}"

        with self._lock:
            self._proc = proc
            self._managed_endpoint = (host, port)
            self._last_fingerprint = tuple(sorted(keys.items()))
            self._logs.clear()

        secrets = list(keys.values())
        threading.Thread(
            target=self._pump_output,
            args=(proc, secrets),
            name="freefall-brain-log",
            daemon=True,
        ).start()

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = self.recent_logs[-1] if self.recent_logs else "brain exited immediately"
                return False, tail
            if is_port_open(host, port, timeout_s=0.15):
                return True, None
            time.sleep(0.08)
        return False, f"Timed out waiting for brain on {host}:{port}"

    def _pump_output(self, proc: subprocess.Popen[bytes], secrets: list[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for raw in proc.stdout:
                line = redact_secrets(raw.decode("utf-8", errors="replace").rstrip(), secrets)
                if line:
                    with self._lock:
                        self._logs.append(line)
        except Exception:
            pass

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._managed_endpoint = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
