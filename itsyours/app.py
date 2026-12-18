"""System-tray application wiring Popover, Overlay, BrainRunner, Settings, and History."""

from __future__ import annotations

import argparse
import sys
import threading
import time
import uuid
from typing import Any

from PySide6.QtCore import QObject, QPointF, QTimer, Qt
from PySide6.QtGui import QAction, QColor, QGuiApplication, QIcon, QLinearGradient, QPainter, QPen, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from .brain_runner import BrainRunner
from .client_session import ClientSession, SessionSignals, hotkey_is_down, parse_hotkey_vks
from .history_dialog import HistoryDialog
from .overlay import OverlayController, ink_item_from_wire
from .popover import FloatingIconWindow, PopoverWindow
from .settings_dialog import SettingsDialog
from .settings_store import (
    AppSettings,
    SettingsStore,
    StepRecord,
    TaskRecord,
    default_freefall_env_path,
    provider_for,
)
from .theme import BuddyState, current_palette, drop_painter_path


def make_tray_icon(state: BuddyState = BuddyState.IDLE) -> QIcon:
    """Render a crisp 64x64 Freefall Drop icon for the Windows system tray."""
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pal = current_palette()
    c0, c1, c2 = pal.gradient_for(state)
    grad = QLinearGradient(6, 6, 58, 58)
    grad.setColorAt(0.0, c0)
    grad.setColorAt(0.5, c1)
    grad.setColorAt(1.0, c2)
    p.setBrush(grad)
    p.setPen(QPen(QColor(255, 255, 255, 235), 2.5))
    p.drawPath(drop_painter_path(56.0, 4.0, 4.0))
    p.end()
    return QIcon(pm)


_TTS_LOCK = threading.Lock()


def _speak_windows_tts(text: str) -> None:
    if sys.platform != "win32" or not text.strip():
        return

    def run() -> None:
        with _TTS_LOCK:
            try:
                import comtypes
                import comtypes.client

                comtypes.CoInitialize()
                try:
                    voice = comtypes.client.CreateObject("SAPI.SpVoice")
                    voice.Speak(text)
                finally:
                    comtypes.CoUninitialize()
            except Exception:
                pass

    threading.Thread(target=run, name="itsyours-tts", daemon=True).start()


def _foreground_window_label() -> str:
    if sys.platform != "win32":
        return ""
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        buf = ctypes.create_unicode_buffer(256)
        n = user32.GetWindowTextW(hwnd, buf, 256)
        title = buf.value[:n].strip() if n > 0 else ""
        if len(title) > 36:
            title = title[:33].rstrip() + "..."
        return title
    except Exception:
        return ""


def _format_confirm_summary(summary: str) -> str:
    marker = "(the focused element is unknown)"
    if marker not in summary:
        return summary
    win = _foreground_window_label()
    repl = f"(in {win} — no label)" if win else "(active window — no label)"
    return summary.replace(marker, repl)


def _describe_step_line(line: str, ok: bool, via: str) -> str:
    verb = (line.split(None, 1)[0] if line else "step").lower()
    if not ok:
        return f"Failed: {line[:36]}"
    if via == "dry-run":
        return f"Planned {line[:36]}"
    if verb in ("type", "el_type"):
        return f"Typed ({line[:30]})"
    if verb in ("click", "double", "el_press", "press"):
        return f"Pressed ({line[:32]})"
    return line[:40]


class AppController(QObject):
    """Coordinates UI windows, local BrainRunner, WebSocket ClientSession, and tray."""

    def __init__(self, *, store: SettingsStore | None = None, auto_connect: bool = True) -> None:
        super().__init__()
        self.store = store or SettingsStore()
        self.store.vault.import_dotenv(default_freefall_env_path())
        self.settings = self.store.load_settings()
        self.history: list[TaskRecord] = self.store.load_history()
        stale = [t for t in self.history if t.state == "active"]
        if stale:
            now = time.time()
            for t in stale:
                t.state = "stopped"
                if t.ended is None:
                    t.ended = now
            self.store.save_history(self.history)

        self.overlay = OverlayController()
        self.overlay.model.visible = self.settings.show_buddy
        self.overlay.model.follow_pointer = self.settings.follow_cursor
        self.overlay.model.cursor_speed = self.settings.cursor_speed
        self.overlay.model.set_drawing_paused(not self.settings.drawing_on)
        self.overlay.set_visible_to_capture(self.settings.let_model_see_freefall)

        self.popover = PopoverWindow()
        self.popover.set_visible_to_capture(self.settings.let_model_see_freefall)
        self.floating_icon = FloatingIconWindow()
        self.floating_icon.set_visible_to_capture(self.settings.let_model_see_freefall)
        self.settings_dlg: SettingsDialog | None = None
        self.history_dlg: HistoryDialog | None = None

        self.brain = BrainRunner(self.store.vault)
        self.signals = SessionSignals()
        self.session: ClientSession | None = None
        self._current_answer: str | None = None
        self._last_spoken_at: float = 0.0
        self._listening_ptt = False
        self._hotkey_down = False
        self._hotkey_vks = parse_hotkey_vks(self.settings.talk_shortcut)

        self._tray = QSystemTrayIcon(make_tray_icon(BuddyState.IDLE), self)
        self._tray.setToolTip("ItsYours — Ready")
        self._build_tray_menu()
        self._wire_signals()
        self._refresh_ui()

        self._hotkey_timer = QTimer(self)
        self._hotkey_timer.setInterval(33)
        self._hotkey_timer.timeout.connect(self._poll_global_hotkey)
        if sys.platform == "win32":
            self._hotkey_timer.start()

        self.overlay.start()
        self._tray.show()
        self.floating_icon.anchor_near_tray()
        self.floating_icon.show()
        self._topmost_timer = QTimer(self)
        self._topmost_timer.setInterval(1000)
        self._topmost_timer.timeout.connect(self._keep_floating_topmost)
        self._topmost_timer.start()
        if auto_connect:
            QTimer.singleShot(150, self.connect_brain)

    def _keep_floating_topmost(self) -> None:
        self.floating_icon.ensure_topmost()
        if self.popover.isVisible():
            self.popover.ensure_topmost()

    def _build_tray_menu(self) -> None:
        menu = QMenu()
        open_act = QAction("Open ItsYours", menu)
        open_act.triggered.connect(self.toggle_popover)
        menu.addAction(open_act)

        stop_act = QAction("Stop Task", menu)
        stop_act.triggered.connect(self._on_stop)
        menu.addAction(stop_act)

        menu.addSeparator()

        hist_act = QAction("History...", menu)
        hist_act.triggered.connect(self.open_history)
        menu.addAction(hist_act)

        sett_act = QAction("Settings...", menu)
        sett_act.triggered.connect(lambda: self.open_settings("General"))
        menu.addAction(sett_act)

        menu.addSeparator()

        quit_act = QAction("Quit", menu)
        quit_act.triggered.connect(self.shutdown)
        menu.addAction(quit_act)

        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)
        self._tray_menu = menu

    def _wire_signals(self) -> None:
        # Popover actions
        self.popover.ask_submitted.connect(self._on_ask)
        self.floating_icon.clicked.connect(self.toggle_popover)
        self.floating_icon.context_menu_requested.connect(lambda pos: self._tray_menu.popup(pos))
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.applicationStateChanged.connect(
                lambda state: self.popover.hide()
                if state != Qt.ApplicationState.ApplicationActive
                and self.popover.isVisible()
                and not self.popover.in_show_grace()
                else None
            )
        self.popover.mic_toggled.connect(self._on_mic_toggled)
        self.popover.live_toggled.connect(self._on_live_toggled)
        self.popover.capture_visibility_toggled.connect(self._on_capture_visibility_toggled)
        self.popover.mode_selected.connect(self._on_mode_selected)
        self.popover.stop_clicked.connect(self._on_stop)
        self.popover.retry_clicked.connect(self.connect_brain)
        self.popover.answer_copied.connect(self._on_copy_answer)
        self.popover.answer_inserted.connect(self._on_insert_answer)
        self.popover.answer_dismissed.connect(self._on_dismiss_answer)
        self.popover.open_settings_requested.connect(self.open_settings)
        self.popover.open_history_requested.connect(self.open_history)
        self.popover.quit_requested.connect(self.shutdown)

        # Overlay actions
        self.overlay.model.on_stop = self._on_stop
        self.overlay.model.on_confirm = lambda cid, ok: self.session.send_confirm_reply(cid, ok) if self.session else None
        self.overlay.model.on_draw_event = (
            lambda kind, ids, by: self.session.send_draw_event(kind, ids, by) if self.session else None
        )

        # Session signals
        self.signals.connected.connect(self._on_session_connected)
        self.signals.disconnected.connect(self._on_session_disconnected)
        self.signals.label_updated.connect(self._on_label_updated)
        self.signals.task_updated.connect(self._on_task_updated)
        self.signals.clock_report.connect(self._on_clock_report)
        self.signals.say_received.connect(self._on_say)
        self.signals.answer_received.connect(self._on_answer)
        self.signals.error_received.connect(self._on_error)
        self.signals.confirm_requested.connect(self._on_confirm_request)
        self.signals.ink_draw_received.connect(self._on_ink_draw)
        self.signals.command_done.connect(self._on_command_done)
        self.signals.live_state_changed.connect(self._on_live_state)
        self.signals.live_transcript_received.connect(self._on_live_transcript)
        self.signals.live_activity_received.connect(self._on_live_activity)
        self.signals.mic_level_changed.connect(self.overlay.model.set_mic_level)
        self.signals.ptt_state_changed.connect(self._on_ptt_state)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.toggle_popover()

    def show_popover(self) -> None:
        self.popover.show()
        self.popover.anchor_near_tray()
        self.popover.raise_()
        self.popover.activateWindow()
        self.popover.ask_input.setFocus()

    def toggle_popover(self) -> None:
        if self.popover.isVisible():
            self.popover.hide()
        elif not self.popover.was_just_deactivated():
            self.show_popover()

    def open_settings(self, pane: str = "General") -> None:
        if self.settings_dlg is None:
            dlg = SettingsDialog(self.settings, self.store.vault)
            dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            dlg.settings_changed.connect(self._on_settings_updated)
            dlg.keys_changed.connect(self._on_keys_updated)
            dlg.destroyed.connect(lambda _obj=None: setattr(self, "settings_dlg", None))
            self.settings_dlg = dlg
        else:
            self.settings_dlg.load_from(self.settings)
        self.settings_dlg.select_pane(pane)
        self.settings_dlg.show()
        self.settings_dlg.raise_()
        self.settings_dlg.activateWindow()

    def open_history(self) -> None:
        if self.history_dlg is None:
            dlg = HistoryDialog(self.history)
            dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            dlg.replay_requested.connect(self._on_replay)
            dlg.destroyed.connect(lambda _obj=None: setattr(self, "history_dlg", None))
            self.history_dlg = dlg
        else:
            self.history_dlg.set_tasks(self.history)
        self.history_dlg.show()
        self.history_dlg.raise_()
        self.history_dlg.activateWindow()

    # ------------------------------------------------------------------ Brain & Session Lifecycle

    def connect_brain(self) -> None:
        self._disconnect_session()
        self.popover.set_connection_status("connecting", "Starting local brain...")
        started_by_us, note = self.brain.ensure_running(self.settings)
        if not started_by_us and note and "already running" not in note.lower():
            self.popover.set_connection_status("unreachable", note)
            return
        self.session = ClientSession(
            self.settings,
            overlay=self.overlay,
            signals=self.signals,
            owner_token=self.brain.owner_token,
        )
        self.session.start()

    def _disconnect_session(self) -> None:
        if self.session is not None:
            self.session.close()
            self.session = None

    def _on_settings_updated(self, new_settings: AppSettings) -> None:
        old = self.settings
        self.settings = new_settings
        self.store.save_settings(new_settings)
        self._hotkey_vks = parse_hotkey_vks(new_settings.talk_shortcut)

        self.overlay.model.visible = new_settings.show_buddy
        self.overlay.model.follow_pointer = new_settings.follow_cursor
        self.overlay.model.cursor_speed = new_settings.cursor_speed
        self.overlay.model.set_drawing_paused(not new_settings.drawing_on)
        self.overlay.set_visible_to_capture(new_settings.let_model_see_freefall)
        self.popover.set_visible_to_capture(new_settings.let_model_see_freefall)
        self.floating_icon.set_visible_to_capture(new_settings.let_model_see_freefall)

        self._refresh_ui()
        if self.session is not None:
            self.session.settings = new_settings
            if new_settings.memory_enabled and new_settings.memory_text != old.memory_text:
                self.session.set_memory(new_settings.memory_text)
            elif not new_settings.memory_enabled and old.memory_enabled:
                self.session.set_memory("")

        restart_needed = (
            old.provider != new_settings.provider
            or old.model != new_settings.model
            or old.live_provider != new_settings.live_provider
            or old.decider != new_settings.decider
            or old.stt_model != new_settings.stt_model
            or old.voice_local != new_settings.voice_local
            or old.voice_language != new_settings.voice_language
            or old.brain_url != new_settings.brain_url
        )
        reconnect_needed = (
            old.mode != new_settings.mode
            or old.drive_consent != new_settings.drive_consent
            or old.confirm_risky != new_settings.confirm_risky
            or old.capture_mode != new_settings.capture_mode
            or old.private_app != new_settings.private_app
            or old.drawings_visible != new_settings.drawings_visible
            or old.drawing_on != new_settings.drawing_on
        )
        if restart_needed:
            self._disconnect_session()
            self.brain.restart_if_managed(new_settings)
            self.connect_brain()
        elif reconnect_needed:
            self.connect_brain()

    def _on_keys_updated(self) -> None:
        self._refresh_ui()
        self._disconnect_session()
        self.brain.restart_if_managed(self.settings)
        self.connect_brain()

    def _refresh_ui(self) -> None:
        p = provider_for(self.settings.provider)
        has_key = True if p.key_account is None else self.store.vault.has(p.key_account)
        self.popover.apply_settings(self.settings, has_key=has_key)
        self.popover.set_recent_tasks(self.history)
        active = next((t for t in self.history if t.state == "active"), None)
        self.popover.set_current_task(active)

    # ------------------------------------------------------------------ User Actions

    def _on_ask(self, text: str) -> None:
        low = text.strip().lower()
        if low in {"reopen last task", "open last task", "replay last task", "pichla task kholo"}:
            prev = next((t for t in self.history if t.title.strip()), None)
            if prev is not None:
                self._on_replay(prev.title)
                return
        # In Drive mode, hide the always-on-top popover so invisible-to-model UI never eats desktop clicks.
        if self.settings.effective_mode() == "drive" and self.popover.isVisible():
            self.popover.hide()
        if self.session is None or not self.session.connected:
            self.connect_brain()
            QTimer.singleShot(450, lambda: self.session.send_text(text) if self.session and self.session.connected else None)
            return
        self.session.send_text(text)

    def _on_replay(self, title: str) -> None:
        if not self.settings.drive_consent:
            self.settings.mode = "dry-run"
            self.store.save_settings(self.settings)
        self._refresh_ui()
        if self.session and self.session.connected:
            self.session.send_text(title, replay=True)

    def _on_mic_toggled(self) -> None:
        if self.session is None:
            return
        if self._listening_ptt:
            self.session.stop_listening(send_end=True)
        else:
            self.session.start_listening(for_live=False)

    def _on_live_toggled(self, on: bool) -> None:
        if self.session is None:
            self.popover.set_live(False)
            return
        self.session.set_live(on)

    def _on_mode_selected(self, mode: str) -> None:
        if mode == "drive" and not self.settings.drive_consent:
            self.open_settings("Safety")
            return
        if mode != self.settings.mode:
            self.settings.mode = mode
            self.store.save_settings(self.settings)
            self._refresh_ui()
            self.connect_brain()

    def _on_stop(self) -> None:
        if self.session is not None:
            self.session.user_stop()

    def _on_copy_answer(self) -> None:
        if self._current_answer:
            cb = QGuiApplication.clipboard()
            if cb:
                cb.setText(self._current_answer)
            self.popover.set_answer(self._current_answer, "Copied")

    def _on_insert_answer(self) -> None:
        if self._current_answer and self.session and self.session.connected:
            self.session.insert_answer(self._current_answer)
            self.popover.set_answer(self._current_answer, "Inserting...")

    def _on_dismiss_answer(self) -> None:
        self._current_answer = None
        self.popover.set_answer(None)

    def _poll_global_hotkey(self) -> None:
        if self.session is None or not self.session.connected or self.session.live_on:
            return
        down = hotkey_is_down(self._hotkey_vks)
        if down and not self._hotkey_down:
            self._hotkey_down = True
            self.session.start_listening(for_live=False)
        elif not down and self._hotkey_down:
            self._hotkey_down = False
            self.session.stop_listening(send_end=True)

    # ------------------------------------------------------------------ Session Events

    def _on_session_connected(self, info: dict[str, Any]) -> None:
        scope = f"{self.settings.private_app} only" if (self.settings.capture_mode == "app" and self.settings.private_app) else "whole screen"
        prov = info.get("provider") or self.settings.provider
        self.popover.set_connection_status("connected", "", f"Sharing {scope} · {prov}")
        self.popover.set_activity_state(BuddyState.IDLE)
        self._tray.setIcon(make_tray_icon(BuddyState.IDLE))
        self._tray.setToolTip("ItsYours — Ready")

    def _on_session_disconnected(self, why: str) -> None:
        self.popover.set_connection_status("unreachable", why or "Brain disconnected")
        self.popover.set_live(False)
        self.overlay.model.set_state(BuddyState.IDLE, text="")
        self._tray.setIcon(make_tray_icon(BuddyState.PAUSED))

    def _on_label_updated(self, label: str, detail: str) -> None:
        self.overlay.model.set_label(label, detail or None)
        st = BuddyState.from_label(label)
        if st == BuddyState.LISTENING and not self._listening_ptt and not (self.session and self.session.live_on):
            st = BuddyState.IDLE
        self.popover.set_activity_state(st, detail or st.word)
        self._tray.setIcon(make_tray_icon(st))
        self._tray.setToolTip(f"ItsYours — {st.word or 'Ready'}")

    def _on_task_updated(self, d: dict[str, Any]) -> None:
        sess_id = self.session.session_id if self.session else ""
        run_key = f"{sess_id}/{d.get('task_id')}"
        state = str(d.get("state") or "active")
        title = str(d.get("title") or "")
        notes_raw = d.get("notes") or []
        notes = [notes_raw] if isinstance(notes_raw, str) else [str(n) for n in notes_raw]
        now = time.time()

        existing = next((t for t in self.history if t.run == run_key), None)
        if existing is not None:
            existing.state = state
            existing.title = title
            if notes:
                existing.notes = notes
            if state in ("done", "stopped") and existing.ended is None:
                existing.ended = now
        else:
            existing = TaskRecord(
                id=uuid.uuid4().hex,
                run=run_key,
                title=title,
                state=state,
                started=now,
                ended=now if state in ("done", "stopped") else None,
                mode=self.settings.effective_mode(),
                notes=notes,
            )
            self.history.insert(0, existing)
            del self.history[100:]

        if state == "done" and self.overlay.model.state != BuddyState.ERROR:
            self.overlay.model.set_state(BuddyState.DONE)
            if (
                self.settings.speak_replies
                and not (self.session and self.session.live_on)
                and (time.monotonic() - self._last_spoken_at) > 3.0
            ):
                spoken = (notes[-1] if notes else "") or (f"Done: {title}" if title else "")
                if spoken:
                    self._last_spoken_at = time.monotonic()
                    _speak_windows_tts(spoken)
        self.store.save_history(self.history)
        active = next((t for t in self.history if t.state == "active"), None)
        self.popover.set_current_task(active)
        self.popover.set_recent_tasks(self.history)
        if self.history_dlg and self.history_dlg.isVisible():
            self.history_dlg.set_tasks(self.history)

    def _on_command_done(self, payload: dict[str, Any]) -> None:
        cmd = payload.get("cmd") or {}
        res = payload.get("result") or {}
        cmd_id = str(cmd.get("cmd_id") or "")
        line = str(cmd.get("line") or "")
        ok = bool(res.get("ok"))
        via = str((res.get("observed") or {}).get("via") or "")
        active = next((t for t in self.history if t.state == "active"), None)
        if active is None:
            return
        step = StepRecord(
            id=cmd_id,
            line=line,
            text=_describe_step_line(line, ok, via),
            status="done" if ok else "failed",
            ok=ok,
            via=via,
        )
        idx = next((i for i, s in enumerate(active.steps) if s.id == cmd_id), None)
        if idx is not None:
            active.steps[idx] = step
        else:
            active.steps.append(step)
        self.popover.set_current_task(active)

    def _on_clock_report(self, d: dict[str, Any]) -> None:
        cmd_id = str(d.get("cmd_id") or "")
        sess_id = self.session.session_id if self.session else ""
        prefix = f"{sess_id}/"
        for t in self.history:
            if not t.run.startswith(prefix):
                continue
            step = next((s for s in t.steps if s.id == cmd_id), None)
            if step is not None:
                step.see = d.get("obs")
                step.send = d.get("net")
                step.think = d.get("inf")
                step.act = d.get("disp")
                step.app = d.get("app")
                step.check = d.get("fb")
                self.store.save_history(self.history)
                if t.state == "active":
                    self.popover.set_current_task(t)
                break

    def _on_say(self, text: str) -> None:
        self.overlay.model.say(text)
        if self.settings.speak_replies and not (self.session and self.session.live_on):
            self._last_spoken_at = time.monotonic()
            _speak_windows_tts(text)

    def _on_answer(self, text: str) -> None:
        self._current_answer = text
        self.popover.set_answer(text)
        if self.settings.speak_replies and not (self.session and self.session.live_on):
            self._last_spoken_at = time.monotonic()
            _speak_windows_tts(text)

    def _on_error(self, code: str, message: str) -> None:
        self.overlay.model.show_error(message or code)
        if self._current_answer and code == "insert":
            self.popover.set_answer(self._current_answer, "Insert failed")

    def _on_confirm_request(self, confirm_id: str, summary: str, countdown_s: float) -> None:
        self.overlay.model.request_confirm(confirm_id, _format_confirm_summary(summary), countdown_s)
        self.popover.set_activity_state(BuddyState.WAITING, "Waiting for you")

    def _on_ink_draw(self, data: dict[str, Any]) -> None:
        if data.get("shape") == "clear":
            self.overlay.model.clear_ink(by_user=False)
            return
        mapping = self.session._latest_mapping if self.session else None
        item = ink_item_from_wire(data, mapping)
        if item is not None:
            self.overlay.model.add_ink(item)

    def _on_live_state(self, d: dict[str, Any]) -> None:
        on = bool(d.get("on"))
        prov = str(d.get("provider") or "")
        err = d.get("error")
        self.popover.set_live(on, prov)
        self.overlay.model.set_state(BuddyState.LISTENING if on else BuddyState.IDLE)
        if err:
            self.overlay.model.show_error(str(err))

    def _on_live_transcript(self, d: dict[str, Any]) -> None:
        text = str(d.get("text") or "")
        if d.get("role") == "user":
            self.overlay.model.transcript(text)
        else:
            self.overlay.model.say(text)

    def _on_live_activity(self, d: dict[str, Any]) -> None:
        if d.get("who") == "user" and d.get("active"):
            self.overlay.model.set_state(BuddyState.LISTENING)

    def _on_ptt_state(self, on: bool) -> None:
        self._listening_ptt = on
        self.popover.set_listening(on)
        self._tray.setIcon(make_tray_icon(BuddyState.LISTENING if on else BuddyState.IDLE))

    def _on_capture_visibility_toggled(self, visible: bool) -> None:
        self.settings.let_model_see_freefall = bool(visible)
        self.store.save_settings(self.settings)
        self.overlay.set_visible_to_capture(self.settings.let_model_see_freefall)
        self.popover.set_visible_to_capture(self.settings.let_model_see_freefall)
        self.floating_icon.set_visible_to_capture(self.settings.let_model_see_freefall)
        if self.settings_dlg is not None:
            self.settings_dlg.load_from(self.settings)

    def shutdown(self) -> None:
        self._hotkey_timer.stop()
        self.store.save_settings(self.settings)
        self.store.save_history(self.history)
        self._disconnect_session()
        self.brain.stop()
        self.overlay.stop()
        self.floating_icon.close()
        self._tray.hide()
        QApplication.quit()


SINGLE_INSTANCE_NAME = "itsyours-freefall-ui"


def notify_running_instance(name: str = SINGLE_INSTANCE_NAME, *, show_popover: bool = False) -> bool:
    """If an ItsYours instance is already listening on ``name``, notify it and return True."""
    sock = QLocalSocket()
    sock.connectToServer(name)
    if not sock.waitForConnected(250):
        return False
    payload = b"show\n" if show_popover else b"ping\n"
    sock.write(payload)
    sock.flush()
    sock.waitForBytesWritten(250)
    # Wait for the listening instance to read the command and close the pipe cleanly.
    sock.waitForDisconnected(250)
    sock.close()
    return True


def start_instance_server(ctrl: AppController, name: str = SINGLE_INSTANCE_NAME) -> QLocalServer:
    """Listen for secondary launches so only one ItsYours overlay/session runs at a time."""
    QLocalServer.removeServer(name)
    srv = QLocalServer(ctrl)
    active_conns: set[QLocalSocket] = set()
    if srv.listen(name):

        def on_new() -> None:
            while srv.hasPendingConnections():
                conn = srv.nextPendingConnection()
                if conn is None:
                    continue
                active_conns.add(conn)
                buf = bytearray()

                def consume(c: QLocalSocket = conn, b: bytearray = buf) -> None:
                    data = bytes(c.readAll())
                    if data:
                        b.extend(data)
                    if b"\n" in b:
                        msg = bytes(b).decode("utf-8", errors="ignore").strip().lower()
                        b.clear()
                        if "show" in msg:
                            ctrl.show_popover()
                        c.close()

                def cleanup(c: QLocalSocket = conn) -> None:
                    active_conns.discard(c)
                    c.deleteLater()

                conn.readyRead.connect(consume)
                conn.readChannelFinished.connect(consume)
                conn.disconnected.connect(cleanup)
                if conn.bytesAvailable() > 0:
                    consume()

        srv.newConnection.connect(on_new)
    return srv


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ItsYours Freefall Windows UI")
    parser.add_argument("--show-popover", action="store_true", help="Show the tray popover immediately on launch")
    parser.add_argument("--no-connect", action="store_true", help="Do not auto-start/connect to brain on launch")
    args = parser.parse_args(argv)

    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("ItsYours")

    if notify_running_instance(show_popover=args.show_popover):
        return 0

    ctrl = AppController(auto_connect=not args.no_connect)
    _instance_srv = start_instance_server(ctrl)
    if args.show_popover:
        ctrl.show_popover()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
