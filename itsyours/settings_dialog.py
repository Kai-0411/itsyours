"""700x520 Settings Dialog matching Freefall's SettingsView.swift."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from freefall.act.ax_win import is_trusted as uia_is_trusted
from freefall.act.ax_win import list_target_windows

from .settings_store import (
    KEY_ACCOUNTS,
    LANGUAGES,
    PROVIDERS,
    AppSettings,
    KeyVault,
    default_freefall_env_path,
    provider_for,
)
from .theme import current_palette


def _list_audio_inputs() -> list[str]:
    try:
        import sounddevice as sd

        seen: list[str] = []
        for dev in sd.query_devices():
            if dev.get("max_input_channels", 0) > 0:
                name = str(dev.get("name") or "").strip()
                if name and name not in seen:
                    seen.append(name)
        return seen
    except Exception:
        return []


def _list_running_apps() -> list[str]:
    try:
        wins = list_target_windows(target_app="")
        seen: list[str] = []
        for _hwnd, _pid, _rect, app_name in wins:
            if app_name and app_name not in seen:
                seen.append(app_name)
        return sorted(seen, key=str.lower)
    except Exception:
        return []


class SettingsDialog(QDialog):
    """Multi-pane Freefall settings + Windows DPAPI API key manager."""

    settings_changed = Signal(object)  # emits updated AppSettings
    keys_changed = Signal()

    PANES = ("General", "Voice", "Models", "Safety", "Shortcuts", "Privacy", "About")

    def __init__(self, settings: AppSettings, vault: KeyVault, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("ItsYours Settings")
        self.resize(700, 520)
        self._settings = settings
        self._vault = vault
        self._loading = False
        self._build_ui()
        self._apply_theme()
        self.load_from(settings)

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.sidebar = QListWidget()
        self.sidebar.setFixedWidth(170)
        self.sidebar.setObjectName("Sidebar")
        for pane in self.PANES:
            self.sidebar.addItem(QListWidgetItem(pane))
        root.addWidget(self.sidebar)

        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(20, 16, 20, 16)
        right_lay.setSpacing(12)

        self.pane_title = QLabel("General")
        self.pane_title.setObjectName("PaneTitle")
        right_lay.addWidget(self.pane_title)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._wrap_scroll(self._build_general()))
        self.stack.addWidget(self._wrap_scroll(self._build_voice()))
        self.stack.addWidget(self._wrap_scroll(self._build_models()))
        self.stack.addWidget(self._wrap_scroll(self._build_safety()))
        self.stack.addWidget(self._wrap_scroll(self._build_shortcuts()))
        self.stack.addWidget(self._wrap_scroll(self._build_privacy()))
        self.stack.addWidget(self._wrap_scroll(self._build_about()))
        right_lay.addWidget(self.stack, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("Done")
        close_btn.setObjectName("PrimaryBtn")
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        right_lay.addLayout(btn_row)
        root.addWidget(right, 1)

        self.sidebar.currentRowChanged.connect(self._on_pane_changed)
        self.sidebar.setCurrentRow(0)

    @staticmethod
    def _wrap_scroll(widget: QWidget) -> QScrollArea:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(widget)
        return scroll

    def _on_pane_changed(self, row: int) -> None:
        if 0 <= row < len(self.PANES):
            self.pane_title.setText(self.PANES[row])
            self.stack.setCurrentIndex(row)
            if self.PANES[row] == "Privacy":
                self._refresh_apps_and_perms()
            elif self.PANES[row] == "Voice":
                self._refresh_mics()
            elif self.PANES[row] == "Models":
                self._refresh_key_status()

    def select_pane(self, name: str) -> None:
        if name in self.PANES:
            self.sidebar.setCurrentRow(self.PANES.index(name))

    # ------------------------------------------------------------------ Panes

    def _build_general(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(10)

        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["dry-run", "background", "drive", "guide"])
        self.mode_combo.currentTextChanged.connect(self._emit_settings)
        form.addRow("Default / active mode", self.mode_combo)

        self.show_buddy_cb = QCheckBox("Show the companion Drop on screen")
        self.show_buddy_cb.toggled.connect(self._emit_settings)
        form.addRow("Companion", self.show_buddy_cb)

        self.follow_cursor_cb = QCheckBox("Follow my cursor when idle")
        self.follow_cursor_cb.toggled.connect(self._emit_settings)
        form.addRow("", self.follow_cursor_cb)

        self.drawing_on_cb = QCheckBox("Let ItsYours draw highlights, arrows and cards")
        self.drawing_on_cb.toggled.connect(self._emit_settings)
        form.addRow("Drawings", self.drawing_on_cb)

        self.drawings_visible_cb = QCheckBox("Let the model see its own drawings in frames")
        self.drawings_visible_cb.toggled.connect(self._emit_settings)
        form.addRow("", self.drawings_visible_cb)

        self.cursor_speed_combo = QComboBox()
        self.cursor_speed_combo.addItems(["slow", "normal", "fast"])
        self.cursor_speed_combo.currentTextChanged.connect(self._emit_settings)
        form.addRow("Pointer flight speed", self.cursor_speed_combo)
        return w

    def _build_voice(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(10)

        self.mic_combo = QComboBox()
        self.mic_combo.currentIndexChanged.connect(self._emit_settings)
        form.addRow("Microphone", self.mic_combo)

        self.voice_local_cb = QCheckBox("Voice stays local (use whisper-local on 127.0.0.1:8178)")
        self.voice_local_cb.toggled.connect(self._emit_settings)
        form.addRow("Speech-to-text", self.voice_local_cb)

        self.lang_combo = QComboBox()
        for code, label in LANGUAGES:
            self.lang_combo.addItem(label, code)
        self.lang_combo.currentIndexChanged.connect(self._emit_settings)
        form.addRow("Spoken language", self.lang_combo)

        self.speak_replies_cb = QCheckBox("Read say replies aloud")
        self.speak_replies_cb.toggled.connect(self._emit_settings)
        form.addRow("Spoken replies", self.speak_replies_cb)

        note = QLabel("Audio captures at 24 kHz mono PCM16 (40 ms chunks) while holding Push-to-Talk or in Live mode.")
        note.setWordWrap(True)
        note.setObjectName("MutedNote")
        form.addRow(note)
        return w

    def _build_models(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(10)

        self.brain_url_edit = QLineEdit()
        self.brain_url_edit.editingFinished.connect(self._emit_settings)
        form.addRow("Brain WebSocket URL", self.brain_url_edit)

        self.auto_brain_cb = QCheckBox("Start freefall serve automatically for loopback URLs")
        self.auto_brain_cb.toggled.connect(self._emit_settings)
        form.addRow("Auto-start brain", self.auto_brain_cb)

        self.provider_combo = QComboBox()
        for p in PROVIDERS:
            self.provider_combo.addItem(p.name)
        self.provider_combo.currentTextChanged.connect(self._on_provider_changed)
        form.addRow("Provider", self.provider_combo)

        self.model_edit = QLineEdit()
        self.model_edit.editingFinished.connect(self._emit_settings)
        form.addRow("Model ID (Text box)", self.model_edit)

        self.ptt_stt_combo = QComboBox()
        self.ptt_stt_combo.setEditable(True)
        self.ptt_stt_combo.addItems(
            ["auto", "gemini:gemini-3.5-flash-lite", "openai:gpt-4o-mini-transcribe", "deepseek:asr"]
        )
        self.ptt_stt_combo.currentTextChanged.connect(self._emit_settings)
        form.addRow("Push-to-Talk (Ctrl+Shift+Space)", self.ptt_stt_combo)

        self.live_provider_edit = QLineEdit()
        self.live_provider_edit.editingFinished.connect(self._emit_settings)
        form.addRow("Live Voice model (Live toggle)", self.live_provider_edit)

        self.decider_combo = QComboBox()
        self.decider_combo.setEditable(True)
        self.decider_combo.addItems(["local", "gemini:gemini-decision-2", "openai:gpt-6-luna"])
        self.decider_combo.currentTextChanged.connect(self._emit_settings)
        form.addRow("Decider (safety/checks)", self.decider_combo)

        self.provider_hint_lbl = QLabel()
        self.provider_hint_lbl.setWordWrap(True)
        self.provider_hint_lbl.setObjectName("MutedNote")
        form.addRow("", self.provider_hint_lbl)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        form.addRow(sep)

        self.key_account_combo = QComboBox()
        self.key_account_combo.addItems(list(KEY_ACCOUNTS))
        self.key_account_combo.currentTextChanged.connect(self._refresh_key_status)
        form.addRow("API Key Account", self.key_account_combo)

        self.key_status_lbl = QLabel()
        form.addRow("Status", self.key_status_lbl)

        key_entry_row = QHBoxLayout()
        self.key_input = QLineEdit()
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_input.setPlaceholderText("Paste API key (encrypted with Windows DPAPI)")
        key_entry_row.addWidget(self.key_input, 1)
        save_key_btn = QPushButton("Save Key")
        save_key_btn.setObjectName("PrimaryBtn")
        save_key_btn.clicked.connect(self._save_key)
        key_entry_row.addWidget(save_key_btn)
        clear_key_btn = QPushButton("Clear")
        clear_key_btn.clicked.connect(self._clear_key)
        key_entry_row.addWidget(clear_key_btn)
        form.addRow("Key value", key_entry_row)

        import_btn = QPushButton("Import keys from freefall/.env")
        import_btn.clicked.connect(self._import_dotenv)
        self.import_note_lbl = QLabel()
        self.import_note_lbl.setObjectName("MutedNote")
        imp_row = QHBoxLayout()
        imp_row.addWidget(import_btn)
        imp_row.addWidget(self.import_note_lbl, 1)
        form.addRow("", imp_row)

        sec_note = QLabel(
            "API keys are encrypted via Windows DPAPI for your Windows account and passed only into the local "
            "freefall brain process environment — never written to config files or logs."
        )
        sec_note.setWordWrap(True)
        sec_note.setObjectName("MutedNote")
        form.addRow(sec_note)
        return w

    def _build_safety(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(10)

        self.confirm_combo = QComboBox()
        self.confirm_combo.addItems(["strict", "balanced", "light"])
        self.confirm_combo.currentTextChanged.connect(self._emit_settings)
        form.addRow("Confirmations", self.confirm_combo)

        self.confirm_risky_cb = QCheckBox("Ask before sending, deleting, paying or entering credentials")
        self.confirm_risky_cb.toggled.connect(self._emit_settings)
        form.addRow("", self.confirm_risky_cb)

        self.countdown_spin = QSpinBox()
        self.countdown_spin.setRange(1, 10)
        self.countdown_spin.setSuffix(" s")
        self.countdown_spin.valueChanged.connect(self._emit_settings)
        form.addRow("Pill countdown", self.countdown_spin)

        self.drive_consent_cb = QCheckBox("Allow Drive mode (real SendInput mouse & keyboard)")
        self.drive_consent_cb.toggled.connect(self._emit_settings)
        form.addRow("Drive consent", self.drive_consent_cb)

        self.tol_combo = QComboBox()
        self.tol_combo.addItems(["strict", "standard", "relaxed"])
        self.tol_combo.currentTextChanged.connect(self._emit_settings)
        form.addRow("Pointer tolerance", self.tol_combo)

        stop_lbl = QLabel("Esc twice within 1 second (WH_KEYBOARD_LL hardware hook, always on). Windows UAC/Admin screens remain protected.")
        stop_lbl.setWordWrap(True)
        stop_lbl.setObjectName("MutedNote")
        form.addRow("Kill switch", stop_lbl)
        return w

    def _build_shortcuts(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(10)

        self.talk_shortcut_edit = QLineEdit()
        self.talk_shortcut_edit.editingFinished.connect(self._emit_settings)
        form.addRow("Push to talk (hold)", self.talk_shortcut_edit)

        restore_btn = QPushButton("Restore Ctrl+Shift+Space")
        restore_btn.clicked.connect(lambda: self._restore_default_shortcut())
        form.addRow("", restore_btn)

        form.addRow("Stop everything", QLabel("Esc Esc (always active)"))
        form.addRow("Confirm / Cancel pill", QLabel("Now / Cancel buttons (hover pauses countdown)"))
        return w

    def _build_privacy(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(10)

        self.capture_mode_combo = QComboBox()
        self.capture_mode_combo.addItem("Whole screen", "screen")
        self.capture_mode_combo.addItem("Private mode: one app", "app")
        self.capture_mode_combo.currentIndexChanged.connect(self._emit_settings)
        form.addRow("Share", self.capture_mode_combo)

        self.private_app_combo = QComboBox()
        self.private_app_combo.setEditable(True)
        self.private_app_combo.currentTextChanged.connect(self._emit_settings)
        form.addRow("Target app (Private)", self.private_app_combo)

        self.see_freefall_cb = QCheckBox("Show ItsYours in screenshots and model frames")
        self.see_freefall_cb.toggled.connect(self._emit_settings)
        form.addRow("Capture filter", self.see_freefall_cb)

        self.memory_enabled_cb = QCheckBox("Send local memory note to planner")
        self.memory_enabled_cb.toggled.connect(self._emit_settings)
        form.addRow("Memory", self.memory_enabled_cb)

        self.memory_edit = QPlainTextEdit()
        self.memory_edit.setMaximumHeight(90)
        self.memory_edit.setPlaceholderText("Optional preferences / context (max 2000 chars)")
        self.memory_edit.textChanged.connect(self._emit_settings)
        form.addRow("Memory text", self.memory_edit)

        self.perm_lbl = QLabel()
        self.perm_lbl.setWordWrap(True)
        form.addRow("Windows status", self.perm_lbl)
        return w

    def _build_about(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(8)
        title = QLabel("ItsYours — Freefall Windows Client (Protocol v1)")
        title.setObjectName("PaneTitle")
        lay.addWidget(title)
        info = QLabel(
            "Local open-source Windows UI built with PySide6 talking to Freefall's Python brain over "
            "ws://127.0.0.1:8765/v1/session.\n\n"
            "Safety & Privacy:\n"
            "• Defaults to Dry-run mode on launch.\n"
            "• Esc twice stops active tasks and releases held keys immediately.\n"
            "• Password fields and UAC/Admin windows are never read or exposed.\n"
            "• API keys stay encrypted locally with Windows DPAPI."
        )
        info.setWordWrap(True)
        lay.addWidget(info)
        lay.addStretch(1)
        return w

    # ------------------------------------------------------------------ Binding & Helpers

    def load_from(self, s: AppSettings) -> None:
        self._loading = True
        try:
            self.mode_combo.setCurrentText(s.mode)
            self.show_buddy_cb.setChecked(s.show_buddy)
            self.follow_cursor_cb.setChecked(s.follow_cursor)
            self.drawing_on_cb.setChecked(s.drawing_on)
            self.drawings_visible_cb.setChecked(s.drawings_visible)
            self.cursor_speed_combo.setCurrentText(s.cursor_speed)

            self._refresh_mics()
            idx_mic = self.mic_combo.findData(s.microphone_name)
            self.mic_combo.setCurrentIndex(max(0, idx_mic))
            self.voice_local_cb.setChecked(s.voice_local)
            idx_lang = self.lang_combo.findData(s.voice_language)
            self.lang_combo.setCurrentIndex(max(0, idx_lang))
            self.speak_replies_cb.setChecked(s.speak_replies)

            self.brain_url_edit.setText(s.brain_url)
            self.auto_brain_cb.setChecked(s.auto_start_brain)
            self.provider_combo.setCurrentText(provider_for(s.provider).name)
            self.model_edit.setText(s.model)
            self.ptt_stt_combo.setCurrentText(s.stt_model or "auto")
            self.live_provider_edit.setText(s.live_provider)
            self.decider_combo.setCurrentText(s.decider or "local")
            self.provider_hint_lbl.setText(provider_for(s.provider).key_hint)
            self._refresh_key_status()

            self.confirm_combo.setCurrentText(getattr(s, "confirm_level", "balanced") or ("balanced" if s.confirm_risky else "light"))
            self.confirm_risky_cb.setChecked(s.confirm_risky)
            self.countdown_spin.setValue(s.countdown)
            self.drive_consent_cb.setChecked(s.drive_consent)
            self.tol_combo.setCurrentText(s.pointer_tolerance)

            self.talk_shortcut_edit.setText(s.talk_shortcut)

            idx_cap = self.capture_mode_combo.findData(s.capture_mode)
            self.capture_mode_combo.setCurrentIndex(max(0, idx_cap))
            self._refresh_apps_and_perms()
            self.private_app_combo.setCurrentText(s.private_app)
            self.see_freefall_cb.setChecked(s.let_model_see_freefall)
            self.memory_enabled_cb.setChecked(s.memory_enabled)
            self.memory_edit.setPlainText(s.memory_text)
        finally:
            self._loading = False

    def _emit_settings(self, *_args: Any) -> None:
        if self._loading:
            return
        s = AppSettings(
            mode=self.mode_combo.currentText(),
            brain_url=self.brain_url_edit.text().strip() or "ws://127.0.0.1:8765/v1/session",
            auto_start_brain=self.auto_brain_cb.isChecked(),
            provider=self.provider_combo.currentText(),
            model=self.model_edit.text().strip() or provider_for(self.provider_combo.currentText()).default_model,
            live_provider=self.live_provider_edit.text().strip() or "gemini-live:gemini-live-1",
            decider=self.decider_combo.currentText().strip() or "local",
            drive_consent=self.drive_consent_cb.isChecked(),
            confirm_risky=(self.confirm_combo.currentText() != "light") and self.confirm_risky_cb.isChecked(),
            confirm_level=self.confirm_combo.currentText(),
            countdown=int(self.countdown_spin.value()),
            show_buddy=self.show_buddy_cb.isChecked(),
            follow_cursor=self.follow_cursor_cb.isChecked(),
            drawing_on=self.drawing_on_cb.isChecked(),
            drawings_visible=self.drawings_visible_cb.isChecked(),
            let_model_see_freefall=self.see_freefall_cb.isChecked(),
            cursor_speed=self.cursor_speed_combo.currentText(),
            capture_mode=str(self.capture_mode_combo.currentData() or "screen"),
            private_app=self.private_app_combo.currentText().strip(),
            pointer_tolerance=self.tol_combo.currentText(),
            talk_shortcut=self.talk_shortcut_edit.text().strip() or "Ctrl+Shift+Space",
            stop_shortcut="Esc Esc",
            voice_local=self.voice_local_cb.isChecked(),
            stt_model="" if self.ptt_stt_combo.currentText().strip().lower() in ("", "auto") else self.ptt_stt_combo.currentText().strip(),
            voice_language=str(self.lang_combo.currentData() or ""),
            speak_replies=self.speak_replies_cb.isChecked(),
            microphone_name=str(self.mic_combo.currentData() or ""),
            memory_enabled=self.memory_enabled_cb.isChecked(),
            memory_text=self.memory_edit.toPlainText()[:2000],
        )
        self._settings = s
        self.settings_changed.emit(s)

    def _on_provider_changed(self, name: str) -> None:
        if self._loading:
            return
        p = provider_for(name)
        self._loading = True
        self.model_edit.setText(p.default_model)
        self.provider_hint_lbl.setText(p.key_hint)
        if p.key_account:
            self.key_account_combo.setCurrentText(p.key_account)
        self._loading = False
        self._refresh_key_status()
        self._emit_settings()

    def _refresh_key_status(self) -> None:
        acc = self.key_account_combo.currentText()
        if self._vault.has(acc):
            self.key_status_lbl.setText("Saved (DPAPI / env)")
        else:
            self.key_status_lbl.setText("Not set")

    def _save_key(self) -> None:
        acc = self.key_account_combo.currentText()
        val = self.key_input.text().strip()
        if not val:
            return
        self._vault.set(acc, val)
        self.key_input.clear()
        self._refresh_key_status()
        self.keys_changed.emit()

    def _clear_key(self) -> None:
        acc = self.key_account_combo.currentText()
        self._vault.delete(acc)
        self._refresh_key_status()
        self.keys_changed.emit()

    def _import_dotenv(self) -> None:
        env_path: Path = default_freefall_env_path()
        imported = self._vault.import_dotenv(env_path)
        if imported:
            self.import_note_lbl.setText(f"Imported: {', '.join(imported)}")
            self._refresh_key_status()
            self.keys_changed.emit()
        else:
            self.import_note_lbl.setText("No new keys found in freefall/.env")

    def _restore_default_shortcut(self) -> None:
        self.talk_shortcut_edit.setText("Ctrl+Shift+Space")
        self._emit_settings()

    def _refresh_mics(self) -> None:
        prev = self.mic_combo.currentData() or self._settings.microphone_name
        self.mic_combo.blockSignals(True)
        self.mic_combo.clear()
        self.mic_combo.addItem("System default", "")
        for name in _list_audio_inputs():
            self.mic_combo.addItem(name, name)
        idx = self.mic_combo.findData(prev)
        self.mic_combo.setCurrentIndex(max(0, idx))
        self.mic_combo.blockSignals(False)

    def _refresh_apps_and_perms(self) -> None:
        prev = self.private_app_combo.currentText() or self._settings.private_app
        self.private_app_combo.blockSignals(True)
        self.private_app_combo.clear()
        for app in _list_running_apps():
            self.private_app_combo.addItem(app)
        if prev:
            self.private_app_combo.setCurrentText(prev)
        self.private_app_combo.blockSignals(False)

        admin = False
        if sys.platform == "win32":
            try:
                admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
            except Exception:
                admin = False
        uia_ok = uia_is_trusted()
        mics = _list_audio_inputs()
        self.perm_lbl.setText(
            f"Screen capture: ok  |  UI Automation: {'ok' if uia_ok else 'unavailable'}  |  "
            f"Microphone: {'ok' if mics else 'none detected'}  |  "
            f"Privilege: {'Administrator' if admin else 'Standard user (UAC protected)'}"
        )

    def _apply_theme(self) -> None:
        pal = current_palette()
        self.setStyleSheet(
            f"""
            QDialog {{ background: {pal.surface.name()}; color: {pal.ink.name()}; }}
            QListWidget#Sidebar {{
                background: {pal.surface_sunken.name()};
                border: none;
                border-right: 1px solid rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},25);
                padding: 8px 6px;
                color: {pal.ink.name()};
                outline: 0;
            }}
            QListWidget#Sidebar::item {{ padding: 7px 10px; border-radius: 6px; }}
            QListWidget#Sidebar::item:selected,
            QListWidget#Sidebar::item:selected:active,
            QListWidget#Sidebar::item:selected:!active {{
                background: {pal.canopy.name()};
                color: #FFFFFF;
                font-weight: 600;
            }}
            QLabel {{ color: {pal.ink.name()}; font-size: 12.5px; }}
            QLabel#PaneTitle {{ font-size: 16px; font-weight: 600; }}
            QLabel#MutedNote {{ color: {pal.ink2.name()}; font-size: 11.5px; }}
            QLineEdit, QComboBox, QSpinBox, QPlainTextEdit {{
                background: {pal.surface_sunken.name()};
                color: {pal.ink.name()};
                border: 1px solid rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},38);
                border-radius: 6px;
                padding: 4px 8px;
            }}
            QPushButton#PrimaryBtn {{
                background: {pal.canopy.name()};
                color: #FFFFFF;
                border: none;
                border-radius: 7px;
                padding: 6px 14px;
                font-weight: 600;
            }}
            """
        )
