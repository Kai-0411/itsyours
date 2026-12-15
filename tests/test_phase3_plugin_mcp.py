"""Phase 3 tests: Antigravity /itsyours plugin bundle and Windows MCP bridge."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from freefall.config import Config
from freefall.redact import redact
from freefall.server import Hub, _start_windows_control, socket_path
from freefall.server.session import Session
from freefall.types import Frame

from itsyours.mcp_server import ItsYoursBridge, build_mcp, seed_runtime_env
from itsyours.settings_store import AppSettings, SettingsStore

PLUGIN_DIR = Path.home() / ".gemini" / "config" / "plugins" / "itsyours"

ALLOWED_PLUGIN_JSON_KEYS = {
    "name",
    "displayName",
    "description",
    "logo",
    "suggestedPrompts",
    "version",
    "author",
    "homepage",
    "repository",
    "disabled",
}


def test_itsyours_plugin_bundle_matches_contract():
    manifest_path = PLUGIN_DIR / "plugin.json"
    mcp_path = PLUGIN_DIR / "mcp_config.json"
    skill_path = PLUGIN_DIR / "skills" / "itsyours" / "SKILL.md"
    rules_path = PLUGIN_DIR / "rules" / "AGENTS.md"

    assert manifest_path.is_file()
    assert mcp_path.is_file()
    assert skill_path.is_file()
    assert rules_path.is_file()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["name"] == "itsyours"
    assert set(manifest.keys()) <= ALLOWED_PLUGIN_JSON_KEYS
    assert len(manifest.get("suggestedPrompts", [])) == 3
    logo_rel = manifest.get("logo")
    assert logo_rel and not Path(logo_rel).is_absolute()
    logo_path = PLUGIN_DIR / logo_rel
    assert logo_path.is_file()
    assert "<svg" in logo_path.read_text(encoding="utf-8")

    mcp_cfg = json.loads(mcp_path.read_text(encoding="utf-8"))
    servers = mcp_cfg.get("mcpServers", {})
    assert "itsyours-freefall" in servers
    entry = servers["itsyours-freefall"]
    assert Path(entry["command"]).is_file()
    assert entry["args"] == ["-m", "itsyours.mcp_server"]
    assert "env" not in entry  # never inline secrets into plugin mcp_config.json

    skill_text = skill_path.read_text(encoding="utf-8")
    assert skill_text.startswith("---\n")
    assert "\nname: itsyours\n" in skill_text
    assert "\ndescription:" in skill_text

    rules_text = rules_path.read_text(encoding="utf-8")
    assert not rules_text.lstrip().startswith("---")
    assert "Esc" in rules_text


def test_seed_runtime_env_loads_dpapi_and_dotenv_and_downgrades_decider(tmp_path: Path, monkeypatch):
    for var in (
        "GEMINI_API_KEY",
        "OPENROUTER_API_KEY",
        "OPENAI_API_KEY",
        "FREEFALL_PROVIDER",
        "FREEFALL_DECIDER",
        "FREEFALL_LIVE_PROVIDER",
        "FREEFALL_STT",
    ):
        monkeypatch.delenv(var, raising=False)

    store = SettingsStore(tmp_path / "data")
    store.save_settings(AppSettings(provider="Gemini", model="gemini-3.5-flash-lite", decider="openai:gpt-6-luna"))
    fake_gem = "GEM_SECRET_1234567890"
    fake_or = "OR_SECRET_0987654321"
    store.vault.set("GEMINI_API_KEY", fake_gem)

    env_file = tmp_path / ".env"
    env_file.write_text(f"OPENROUTER_API_KEY={fake_or}\nGEMINI_API_KEY=ignored_by_vault\n", encoding="utf-8")

    settings, configured = seed_runtime_env(store, env_file)
    assert settings.provider == "Gemini"
    assert configured == ["GEMINI_API_KEY", "OPENROUTER_API_KEY"]
    assert os.environ["GEMINI_API_KEY"] == fake_gem
    assert os.environ["OPENROUTER_API_KEY"] == fake_or
    assert os.environ["FREEFALL_PROVIDER"] == "gemini:gemini-3.5-flash-lite"
    # No OPENAI_API_KEY -> auto-downgrade decider to offline 'local'
    assert os.environ["FREEFALL_DECIDER"] == "local"
    assert fake_gem not in redact(f"failed with {fake_gem}")


def test_seed_runtime_env_keeps_openai_decider_when_key_present(tmp_path: Path, monkeypatch):
    for var in ("OPENAI_API_KEY", "FREEFALL_DECIDER", "FREEFALL_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    store = SettingsStore(tmp_path / "data")
    store.save_settings(AppSettings(provider="Gemini", model="gemini-3.5-flash-lite", decider="openai:gpt-6-luna"))
    store.vault.set("OPENAI_API_KEY", "SK_TEST_KEY_1234567890")
    seed_runtime_env(store, tmp_path / "missing.env")
    assert os.environ["FREEFALL_DECIDER"] == "openai:gpt-6-luna"


def test_mcp_bridge_probe_and_tools_with_live_control_port(tmp_path: Path, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows loopback control port test")

    port = 18875
    monkeypatch.setenv("FREEFALL_PORT", str(port))
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    store = SettingsStore(tmp_path / "data")
    store.save_settings(AppSettings(mode="dry-run", provider="Demo", model="demo"))

    async def run():
        bridge = ItsYoursBridge()
        server = build_mcp(store=store, env_path=tmp_path / "none.env", bridge=bridge)
        tools = await server.list_tools()
        names = {t.name for t in tools}
        expected = {
            "freefall_observe",
            "freefall_run_task",
            "freefall_task_status",
            "freefall_tasks",
            "freefall_act",
            "freefall_point",
            "freefall_decide",
            "freefall_stop",
            "freefall_set_mode",
            "itsyours_status",
            "itsyours_launch_app",
        }
        assert expected <= names

        # Before server starts -> offline
        st_offline = await bridge.probe()
        assert st_offline == {"brain_listening": False, "app_connected": False, "tasks_count": 0}

        # Start Hub with control channel, no WS client connected yet
        hub = Hub(Config(provider="fake:demo", decider="fake"))
        ctrl_path = socket_path(port)
        async with await _start_windows_control(hub, ctrl_path):
            st_no_app = await bridge.probe()
            assert st_no_app == {"brain_listening": True, "app_connected": False, "tasks_count": 0}

            # Attach one simulated app session
            sess = Session(hub.cfg, ws=Mock())
            sess.local = False
            sess.ring.push(Frame(b"\xff\xd8jpeg", 64, 40, sess.clock.now()))
            hub.sessions.add(sess)
            try:
                st_connected = await bridge.probe()
                assert st_connected["brain_listening"] is True
                assert st_connected["app_connected"] is True
            finally:
                hub.sessions.discard(sess)
                await sess.close()

    asyncio.run(run())


def test_stdio_mcp_roundtrip_end_to_end(tmp_path: Path):
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]

    async def run():
        env = dict(os.environ)
        env["FREEFALL_PORT"] = str(unused_port)
        env["LOCALAPPDATA"] = str(tmp_path / "localappdata")
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "itsyours.mcp_server"],
            env=env,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                tools = await client.list_tools()
                names = [t.name for t in tools.tools]
                assert "freefall_observe" in names
                assert "itsyours_status" in names
                assert "itsyours_launch_app" in names

                st = await client.call_tool("itsyours_status", {})
                status_payload = json.loads(st.content[0].text)
                assert status_payload["app_connected"] is False
                assert "mode" in status_payload
                assert "provider" in status_payload
                assert isinstance(status_payload["configured_key_names"], list)

                # Instant scroll dry-run in offline local session
                started = await client.call_tool("freefall_run_task", {"text": "scroll down", "mode": "dry-run"})
                task_info = json.loads(started.content[0].text)
                assert "task_id" in task_info
                tid = int(task_info["task_id"])

                final = None
                for _ in range(40):
                    res = await client.call_tool("freefall_task_status", {"id": tid})
                    final = json.loads(res.content[0].text)
                    if final.get("state") in ("done", "stopped"):
                        break
                    await asyncio.sleep(0.15)
                assert final is not None and final.get("state") == "done"

    asyncio.run(run())


def test_itsyours_launch_app_already_running_and_spawn_flags(tmp_path: Path, monkeypatch):
    store = SettingsStore(tmp_path / "data")
    store.save_settings(AppSettings(mode="dry-run", provider="Demo", model="demo"))

    class FakeBridge(ItsYoursBridge):
        def __init__(self, states):
            super().__init__()
            self._states = list(states)
            self._idx = 0

        async def probe(self):
            val = self._states[min(self._idx, len(self._states) - 1)]
            self._idx += 1
            return val

    async def run_already():
        b = FakeBridge([{"brain_listening": True, "app_connected": True, "tasks_count": 0}])
        srv = build_mcp(store=store, env_path=tmp_path / "none.env", bridge=b)
        raw = await srv.call_tool("itsyours_launch_app", {"show_popover": True})
        content = raw[0] if isinstance(raw, tuple) else raw
        res = json.loads(content[0].text)
        assert res["already_running"] is True
        assert res["launched"] is False
        assert res["connected"] is True

    asyncio.run(run_already())

    captured = {}

    class DummyProc:
        pid = 42424

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return DummyProc()

    monkeypatch.setattr("itsyours.mcp_server.subprocess.Popen", fake_popen)

    async def run_spawn():
        b = FakeBridge(
            [
                {"brain_listening": False, "app_connected": False, "tasks_count": 0},
                {"brain_listening": True, "app_connected": True, "tasks_count": 0},
            ]
        )
        srv = build_mcp(store=store, env_path=tmp_path / "none.env", bridge=b)
        raw = await srv.call_tool("itsyours_launch_app", {"show_popover": True, "wait_seconds": 2.0})
        content = raw[0] if isinstance(raw, tuple) else raw
        res = json.loads(content[0].text)
        assert res["launched"] is True
        assert res["connected"] is True
        assert res["pid"] == 42424
        assert captured["cmd"] == [sys.executable, "-m", "itsyours", "--show-popover"]
        if sys.platform == "win32":
            assert "close_fds" not in captured["kwargs"]
            assert captured["kwargs"]["creationflags"] != 0

    asyncio.run(run_spawn())
