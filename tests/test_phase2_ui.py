"""Phase 2 tests: Theme/Flight, DPAPI vault, Overlay/Ink, PySide6 UI, and real WS Brain E2E."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from io import BytesIO
from pathlib import Path

import jsonschema
import pytest
import websockets
from PIL import Image
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtWidgets import QApplication

from freefall.act.mapping import Mapping
from freefall.commands import parse_line
from freefall.config import Config
from freefall.elements import parse_table
from freefall.server import Hub
from freefall.types import DisplayGeometry

from itsyours.brain_runner import build_child_env, parse_local_endpoint
from itsyours.client_session import ClientSession, SessionSignals, parse_hotkey_vks
from itsyours.history_dialog import HistoryDialog
from itsyours.overlay import (
    MAX_INK_ITEMS,
    BuddyModel,
    OverlayWindow,
    build_ink_item_from_command,
    ink_item_from_wire,
)
from itsyours.popover import PopoverWindow
from itsyours.settings_dialog import SettingsDialog
from itsyours.settings_store import (
    AppSettings,
    KeyVault,
    SettingsStore,
    StepRecord,
    TaskRecord,
    dpapi_decrypt,
    dpapi_encrypt,
    provider_spec,
)
from itsyours.theme import BuddyState, Flight, drop_painter_path, parse_draw_color

PROTOCOL_PATH = Path(__file__).resolve().parents[1] / "freefall" / "protocol" / "freefall-protocol.v1.json"


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    return app


def _dummy_jpeg(w: int = 128, h: int = 96) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, format="JPEG")
    return buf.getvalue()


def test_theme_drop_flight_and_draw_colors():
    assert BuddyState.from_label("Listening") == BuddyState.LISTENING
    assert BuddyState.from_label("Waiting for you") == BuddyState.WAITING
    assert BuddyState.from_label("Unknown") == BuddyState.IDLE

    path = drop_painter_path(28.0)
    assert not path.isEmpty()
    assert path.boundingRect().width() > 20

    f = Flight.plan(QPointF(100, 400), QPointF(500, 400), now=10.0, speed_name="normal")
    assert f.control.y() < 400.0  # arcs up screen (negative Y)
    mid_pt, _tilt, mid_scale = f.pose(10.0 + f.duration / 2.0)
    assert mid_pt.y() < 400.0 and mid_scale > 1.0
    assert len(f.trail(10.0 + f.duration / 2.0)) > 0
    assert f.finished(10.0 + f.duration + 0.01)

    c = parse_draw_color("blue")
    assert c.red() == 0x42 and c.green() == 0x85 and c.blue() == 0xFF
    c_hex = parse_draw_color("#ff623380")
    assert c_hex.alpha() == 0x80


def test_dpapi_vault_settings_and_history_persistence(tmp_path):
    secret = "AIzaSyTestSecretKeyValue1234567890"
    enc = dpapi_encrypt(secret.encode("utf-8"))
    assert secret.encode("utf-8") not in enc
    assert dpapi_decrypt(enc).decode("utf-8") == secret

    store = SettingsStore(tmp_path)
    store.vault.set("GEMINI_API_KEY", secret)
    assert (tmp_path / "keys.dpapi").exists()
    assert secret.encode("utf-8") not in (tmp_path / "keys.dpapi").read_bytes()
    assert store.vault.get("GEMINI_API_KEY") == secret

    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_API_KEY=ignored_existing\nOPENROUTER_API_KEY=sk-or-test-123\n", encoding="utf-8")
    imported = store.vault.import_dotenv(env_file)
    assert imported == ["OPENROUTER_API_KEY"]
    assert store.vault.get("GEMINI_API_KEY") == secret
    assert store.vault.get("OPENROUTER_API_KEY") == "sk-or-test-123"

    s = store.load_settings()
    assert s.mode == "dry-run"
    s.mode = "drive"
    s.drive_consent = False
    assert s.effective_mode() == "background"
    s.drive_consent = True
    assert s.effective_mode() == "drive"
    s.provider = "Demo"
    assert s.effective_mode() == "dry-run"

    store.save_settings(s)
    reloaded = store.load_settings()
    assert reloaded.provider == "Demo" and reloaded.drive_consent is True

    tasks = [
        TaskRecord(
            id="t1",
            run="s1/1",
            title="Test dry run",
            state="done",
            started=time.time() - 30,
            ended=time.time() - 28,
            mode="dry-run",
            steps=[StepRecord(id="c1", line="click 10 20", text="Planned click", think=120.0, act=5.0)],
        )
    ]
    store.save_history(tasks)
    loaded_hist = store.load_history()
    assert len(loaded_hist) == 1 and loaded_hist[0].steps[0].total_ms == 125.0


def test_brain_runner_helpers():
    assert parse_local_endpoint("ws://127.0.0.1:8765/v1/session") == ("127.0.0.1", 8765)
    assert parse_local_endpoint("ws://localhost:9001/v1/session") == ("127.0.0.1", 9001)
    assert parse_local_endpoint("wss://remote.example.com/v1/session") is None

    s = AppSettings(provider="Gemini", model="gemini-3.5-flash-lite")
    env = build_child_env({}, {"GEMINI_API_KEY": "gk-123"}, s)
    assert env["GEMINI_API_KEY"] == "gk-123"
    assert env["FREEFALL_EXIT_WITH_APP"] == "1"
    assert env["FREEFALL_APP_KEYS"] == "GEMINI_API_KEY"
    assert provider_spec("Gemini", "") == "gemini:gemini-3.5-flash-lite"


def test_buddy_model_confirm_ink_and_overlay_painting(qapp):
    model = BuddyModel(QPointF(200, 200))
    events: list[tuple] = []
    model.on_confirm = lambda cid, ok: events.append(("confirm", cid, ok))
    model.on_draw_event = lambda kind, ids, by: events.append(("draw", kind, ids, by))

    model.request_confirm("c1", "press return (send)", 5.0)
    assert model.state == BuddyState.WAITING and model.confirm is not None
    t0 = model.confirm.start
    model.hover_confirm(True, now=t0)
    model.advance(QPointF(200, 200), now=t0 + 2.0)
    model.hover_confirm(False, now=t0 + 2.0)
    assert model.confirm is not None
    assert model.confirm.remaining(t0 + 2.5) > 4.0

    model.answer_confirm(True)
    assert ("confirm", "c1", True) in events
    assert model.state == BuddyState.WORKING

    mapping = Mapping(1280, 720, 0.0, 0.0, 1920.0, 1080.0, 1)
    cmd_box = parse_line('box 100 100 200 60 "Click me" @b1 color=blue', width=1280, height=720)
    item = build_ink_item_from_command(cmd_box, mapping)
    assert item is not None
    ok, err = model.add_ink(item)
    assert ok and err is None

    cmd_pen = parse_line("pen 100 100 50 0 0 40 speed=fast", width=1280, height=720)
    pen_item = build_ink_item_from_command(cmd_pen, mapping)
    assert pen_item is not None and len(pen_item.points) == 3
    model.add_ink(pen_item)

    wire_ink = ink_item_from_wire({"shape": "rect", "params": {"x": 10, "y": 10, "w": 50, "h": 30}}, mapping)
    assert wire_ink is not None
    model.add_ink(wire_ink)

    # Render OverlayWindow into an offscreen pixmap across states without errors
    win = OverlayWindow(qapp.primaryScreen(), model)
    win.resize(640, 480)
    model.set_state(BuddyState.THINKING, "Thinking")
    model.say("Hello from Freefall")
    model.advance(QPointF(150, 150))
    pm = win.grab()
    assert not pm.isNull()
    win.close()

    model.clear_ink(by_user=True)
    assert ("draw", "cleared", ["b1"], "user") in events

    # Drawing paused refuses new ink
    model.set_drawing_paused(True)
    ok2, err2 = model.add_ink(item)
    assert not ok2 and err2 and "draw_paused" in err2

    # Cap at MAX_INK_ITEMS
    model.set_drawing_paused(False)
    for i in range(MAX_INK_ITEMS + 5):
        c = parse_line(f"circle {20 + i} 20 10", width=1280, height=720)
        it = build_ink_item_from_command(c, mapping)
        assert it is not None
        model.add_ink(it)
    assert len(model.ink) == MAX_INK_ITEMS


def test_popover_settings_and_history_widgets(qapp, tmp_path):
    store = SettingsStore(tmp_path)
    s = AppSettings()
    pop = PopoverWindow()
    assert pop.width() == 360
    pop.apply_settings(s, has_key=False)
    assert pop._mode_buttons["dry-run"].isChecked()
    assert not pop._mode_buttons["drive"].isEnabled()
    assert pop.offer_box.isVisibleTo(pop)

    s.drive_consent = True
    pop.apply_settings(s, has_key=True)
    assert pop._mode_buttons["drive"].isEnabled()
    assert not pop.offer_box.isVisibleTo(pop)

    asked: list[str] = []
    pop.ask_submitted.connect(asked.append)
    pop.ask_input.setText("check weather")
    pop._submit_ask()
    assert asked == ["check weather"]

    pop.set_answer("The file is saved.")
    assert pop.answer_box.isVisibleTo(pop)
    pop.set_current_task(
        TaskRecord(
            id="t1",
            run="s1/1",
            title="Running check",
            state="active",
            started=time.time() - 5,
            steps=[StepRecord(id="1", line="move 10 20", text="Moved", status="done", think=50.0)],
        )
    )
    assert pop.now_wrap.isVisibleTo(pop)
    pop.close()

    dlg = SettingsDialog(s, store.vault)
    assert dlg.width() == 700 and dlg.height() == 520
    dlg.select_pane("Models")
    assert dlg.pane_title.text() == "Models"
    dlg.key_account_combo.setCurrentText("GEMINI_API_KEY")
    dlg.key_input.setText("AIzaDummyTestKey987654")
    dlg._save_key()
    assert store.vault.get("GEMINI_API_KEY") == "AIzaDummyTestKey987654"
    dlg.close()

    hist = HistoryDialog(
        [
            TaskRecord(
                id="t1",
                run="s1/1",
                title="Open Notepad",
                state="done",
                started=time.time() - 60,
                ended=time.time() - 57,
                steps=[StepRecord(id="c1", line="press #1", text="Pressed", see=10, send=2, think=80, act=15)],
            )
        ]
    )
    assert hist.width() == 780 and hist.height() == 520
    replayed: list[str] = []
    hist.replay_requested.connect(replayed.append)
    assert hist._selected is not None and hist._selected.title == "Open Notepad"
    hist.close()

    assert parse_hotkey_vks("Ctrl+Shift+Space") == [0x11, 0x10, 0x20]


def test_real_websocket_protocol_v1_dry_run_end_to_end(qapp):
    schema = json.loads(PROTOCOL_PATH.read_text(encoding="utf-8"))
    hub = Hub(Config(provider="fake:demo", decider="fake", stt="fake:search"))

    port_holder: dict[str, int] = {}
    srv_loop_holder: dict[str, asyncio.AbstractEventLoop] = {}
    ready = threading.Event()
    stop_srv = threading.Event()

    def run_server():
        async def main():
            srv_loop_holder["loop"] = asyncio.get_running_loop()
            async with websockets.serve(hub.websocket, "127.0.0.1", 0) as srv:
                port_holder["port"] = srv.sockets[0].getsockname()[1]
                ready.set()
                while not stop_srv.is_set():
                    await asyncio.sleep(0.05)

        asyncio.run(main())

    srv_thread = threading.Thread(target=run_server, daemon=True)
    srv_thread.start()
    assert ready.wait(5.0)

    settings = AppSettings(
        mode="dry-run",
        brain_url=f"ws://127.0.0.1:{port_holder['port']}/v1/session",
        auto_start_brain=False,
    )
    signals = SessionSignals()
    connected_ev = threading.Event()
    done_ev = threading.Event()
    tasks_seen: list[dict] = []
    cmds_done: list[dict] = []
    says: list[str] = []

    signals.connected.connect(lambda _d: connected_ev.set())
    signals.say_received.connect(says.append)
    signals.command_done.connect(cmds_done.append)

    def on_task(d: dict) -> None:
        tasks_seen.append(d)
        if d.get("state") == "done":
            done_ev.set()

    signals.task_updated.connect(on_task)

    sess = ClientSession(settings, signals=signals, capture_enabled=False, install_input_hook=False)
    # Spy outgoing JSON events to validate every message against freefall-protocol.v1.json
    sent_envelopes: list[dict] = []
    orig_send = sess.send_event

    def checked_send(kind: str, data: dict) -> None:
        env = {"type": kind, "id": "evt_chk", "session": sess.session_id, "ts": 0.1, "data": data}
        jsonschema.validate(env, schema)
        sent_envelopes.append(env)
        orig_send(kind, data)

    sess.send_event = checked_send  # type: ignore[method-assign]
    sess.start()
    try:
        # Pump Qt event loop briefly while WebSocket connects and finishes dry-run task
        deadline = time.monotonic() + 8.0
        while not connected_ev.is_set() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        assert connected_ev.is_set()

        # Push one frame so Brain has a screenshot for turn 1
        disp = DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0, True)
        sess._frames[1] = Mapping(128, 96, 0.0, 0.0, 1920.0, 1080.0, 1)
        sess._latest_mapping = sess._frames[1]
        sess.send_media(1, 1, _dummy_jpeg())
        sess.send_event("media.frame.meta", {"seq": 1, "width": 128, "height": 96, "display": 1, "scale": 1.0})

        sess.send_text("show me a dry run")
        deadline = time.monotonic() + 10.0
        while not done_ev.is_set() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        assert done_ev.is_set(), f"tasks={tasks_seen}, cmds={cmds_done}"
        assert any(e["type"] == "session.create" and e["data"]["platform"] == "windows" for e in sent_envelopes)
        assert any(e["type"] == "computer.command.results" for e in sent_envelopes)
        assert len(cmds_done) >= 3
        assert all(c["result"]["ok"] is True for c in cmds_done)
        assert any("dry run" in s.lower() for s in says)
    finally:
        sess.close()
        stop_srv.set()
        srv_thread.join(timeout=2.0)


def test_real_websocket_guide_ax_query_and_app_controller(qapp, tmp_path, monkeypatch):
    from freefall.providers.fake import FakeProvider
    from itsyours.app import AppController
    from itsyours.overlay import OverlayController

    schema = json.loads(PROTOCOL_PATH.read_text(encoding="utf-8"))
    hub = Hub(Config(provider="fake:demo", decider="fake", stt="fake:search"))
    guide_provider = FakeProvider(
        script=[
            'answer "Click the button highlighted below"\n'
            'box 100 120 140 40 "Target" @t1\n'
            'point 170 140 "Here"\n'
            'click 170 140\n'
            'done "guided"\n'
        ]
    )
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_a, **_kw: guide_provider)

    port_holder: dict[str, int] = {}
    srv_loop_holder: dict[str, asyncio.AbstractEventLoop] = {}
    ready = threading.Event()
    stop_srv = threading.Event()

    def run_server():
        async def main():
            srv_loop_holder["loop"] = asyncio.get_running_loop()
            async with websockets.serve(hub.websocket, "127.0.0.1", 0) as srv:
                port_holder["port"] = srv.sockets[0].getsockname()[1]
                ready.set()
                while not stop_srv.is_set():
                    await asyncio.sleep(0.05)

        asyncio.run(main())

    srv_thread = threading.Thread(target=run_server, daemon=True)
    srv_thread.start()
    assert ready.wait(5.0)

    store = SettingsStore(tmp_path)
    s = AppSettings(
        mode="guide",
        brain_url=f"ws://127.0.0.1:{port_holder['port']}/v1/session",
        auto_start_brain=False,
    )
    store.save_settings(s)

    overlay = OverlayController()
    signals = SessionSignals()
    connected_ev = threading.Event()
    done_ev = threading.Event()
    answers: list[str] = []
    signals.connected.connect(lambda _d: connected_ev.set())
    signals.answer_received.connect(answers.append)
    signals.task_updated.connect(lambda d: done_ev.set() if d.get("state") == "done" else None)

    sess = ClientSession(s, overlay=overlay, signals=signals, capture_enabled=False, install_input_hook=False)
    sent_types: list[str] = []
    orig_send = sess.send_event

    def checked_send(kind: str, data: dict) -> None:
        env = {"type": kind, "id": "evt_chk", "session": sess.session_id, "ts": 0.1, "data": data}
        jsonschema.validate(env, schema)
        sent_types.append(kind)
        orig_send(kind, data)

    sess.send_event = checked_send  # type: ignore[method-assign]
    sess.start()
    try:
        deadline = time.monotonic() + 8.0
        while not connected_ev.is_set() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        assert connected_ev.is_set()

        sess._frames[1] = Mapping(640, 480, 0.0, 0.0, 1920.0, 1080.0, 1)
        sess._latest_mapping = sess._frames[1]
        sess.send_media(1, 1, _dummy_jpeg(640, 480))
        sess.send_event("media.frame.meta", {"seq": 1, "width": 640, "height": 480, "display": 1, "scale": 1.0})

        sess.send_text("where do I click?")
        deadline = time.monotonic() + 10.0
        while not done_ev.is_set() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        assert done_ev.is_set()
        assert answers and "Click the button" in answers[0]
        # Guide box + point label drawn on overlay (and no click executed)
        assert len(overlay.model.ink) >= 2
        assert overlay.model.hold_until is not None

        # Verify ax.query -> ax.result and confirm.request -> confirm.reply over real WS
        assert len(hub.sessions) == 1
        srv_sess = next(iter(hub.sessions))
        srv_sess.capabilities.add("ax.query")
        overlay.model.on_confirm = lambda cid, ok: sess.send_confirm_reply(cid, ok)
        signals.confirm_requested.connect(lambda cid, summ, sec: overlay.model.request_confirm(cid, summ, sec))

        async def roundtrip():
            els = await srv_sess.ax_query()
            ok = await srv_sess.request("c_ws_1", "confirm.request", 5.0, confirm_id="c_ws_1", summary="test", countdown_s=5.0)
            return els, ok

        fut = asyncio.run_coroutine_threadsafe(roundtrip(), srv_loop_holder["loop"])
        deadline = time.monotonic() + 5.0
        while not fut.done() and time.monotonic() < deadline:
            qapp.processEvents()
            if overlay.model.confirm is not None:
                overlay.model.answer_confirm(True)
            time.sleep(0.02)
        els, approved = fut.result(timeout=2.0)
        assert isinstance(els, list) and approved is True
        assert "ax.result" in sent_types and "confirm.reply" in sent_types
    finally:
        sess.close()
        overlay.stop()
        stop_srv.set()
        srv_thread.join(timeout=2.0)

    # AppController UI smoke check (popover, settings, history, clean shutdown)
    ctrl = AppController(store=store, auto_connect=False)
    ctrl.toggle_popover()
    assert ctrl.popover.isVisible()
    ctrl.open_settings("Models")
    assert ctrl.settings_dlg is not None and ctrl.settings_dlg.isVisible()
    ctrl.open_history()
    assert ctrl.history_dlg is not None and ctrl.history_dlg.isVisible()
    ctrl.settings_dlg.close()
    ctrl.history_dlg.close()
    ctrl.popover.hide()
    ctrl._hotkey_timer.stop()
    ctrl.overlay.stop()
    ctrl._tray.hide()


def test_real_brain_runner_and_app_controller_live_connect(qapp, tmp_path):
    import socket
    from itsyours.app import AppController

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    store = SettingsStore(tmp_path)
    s = AppSettings(
        mode="dry-run",
        provider="Demo",
        model="demo",
        brain_url=f"ws://127.0.0.1:{port}/v1/session",
        auto_start_brain=True,
    )
    store.save_settings(s)

    ctrl = AppController(store=store, auto_connect=True)
    try:
        deadline = time.monotonic() + 10.0
        while not (ctrl.session and ctrl.session.connected) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.03)
        assert ctrl.brain.is_running
        assert ctrl.session is not None and ctrl.session.connected
        assert "Ready" in ctrl._tray.toolTip() or ctrl.popover.status_lbl.text() == "Ready"
        # Wait for real capture loop to send at least one change-gated frame
        deadline = time.monotonic() + 5.0
        while ctrl.session._latest_mapping is None and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.03)
        assert ctrl.session._latest_mapping is not None
        assert ctrl.session._frame_seq >= 1
    finally:
        ctrl._hotkey_timer.stop()
        ctrl._disconnect_session()
        ctrl.brain.stop()
        ctrl.overlay.stop()
        ctrl._tray.hide()
        assert not ctrl.brain.is_running


def test_overlay_ink_stays_click_through_and_drive_jitter_arbiter(qapp):
    # 1. Drawn box/highlight ink must stay click-through so Drive clicks land underneath.
    model = BuddyModel(QPointF(50, 50))
    mapping = Mapping(1280, 720, 0.0, 0.0, 1920.0, 1080.0, 1)
    cmd_box = parse_line('box 100 100 120 50 "target"', width=1280, height=720)
    item = build_ink_item_from_command(cmd_box, mapping)
    assert item is not None
    model.add_ink(item)

    win = OverlayWindow(qapp.primaryScreen(), model)
    win.resize(1920, 1080)
    _ = win.grab()
    win.update_hit_test(QPointF(180.0, 175.0))
    assert win._click_through is True
    win.close()

    # 2. User-input arbiter: dry-run never interrupts on mouse_move; drive tolerates 1-2 jitter events.
    s_dry = AppSettings(mode="dry-run")
    sess_dry = ClientSession(s_dry, capture_enabled=False, install_input_hook=False)
    sess_dry.busy = True
    assert sess_dry._should_interrupt_on_user_input("mouse_move", now=1.0) is False

    s_drive = AppSettings(mode="drive", drive_consent=True, pointer_tolerance="standard")
    sess_drive = ClientSession(s_drive, capture_enabled=False, install_input_hook=False)
    sess_drive.busy = True
    assert sess_drive._should_interrupt_on_user_input("mouse_move", now=1.00) is False
    assert sess_drive._should_interrupt_on_user_input("mouse_move", now=1.05) is False
    assert sess_drive._should_interrupt_on_user_input("mouse_move", now=1.10) is True
    assert sess_drive._should_interrupt_on_user_input("mouse_down", now=1.15) is True


def test_single_instance_guard_signals_existing_controller(qapp, tmp_path):
    import threading
    import uuid
    from itsyours.app import AppController, notify_running_instance, start_instance_server

    store = SettingsStore(tmp_path)
    ctrl = AppController(store=store, auto_connect=False)
    srv_name = f"itsyours-test-{uuid.uuid4().hex}"
    srv = start_instance_server(ctrl, name=srv_name)
    res: list[bool] = []
    t = threading.Thread(target=lambda: res.append(notify_running_instance(srv_name, show_popover=True)))
    try:
        assert not ctrl.popover.isVisible()
        t.start()
        deadline = time.monotonic() + 2.0
        while (t.is_alive() or not ctrl.popover.isVisible()) and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)
        t.join(timeout=1.0)
        assert res == [True]
        assert ctrl.popover.isVisible()
    finally:
        srv.close()
        ctrl.popover.hide()
        ctrl._hotkey_timer.stop()
        ctrl.overlay.stop()
        ctrl._tray.hide()
