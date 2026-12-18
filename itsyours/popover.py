"""360px System-Tray Popover matching Freefall's PopoverView.swift."""

from __future__ import annotations

import ctypes
import sys
import time
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .settings_store import AppSettings, TaskRecord, format_ago, format_duration, provider_for
from .theme import BuddyState, Palette, current_palette, drop_painter_path

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011


def _apply_capture_visibility(widget: QWidget, on: bool) -> None:
    if sys.platform == "win32" and widget.isVisible():
        try:
            hwnd = int(widget.winId())
            ctypes.WinDLL("user32", use_last_error=True).SetWindowDisplayAffinity(
                hwnd, WDA_NONE if on else WDA_EXCLUDEFROMCAPTURE
            )
        except Exception:
            pass

MODE_INFO: tuple[tuple[str, str, str], ...] = (
    ("dry-run", "Dry-run", "Shows what it would do. Nothing is clicked."),
    ("background", "Background", "Acts in your apps while you keep working. Your pointer stays put."),
    ("drive", "Drive", "Uses your real mouse and keyboard. Move to take over."),
    ("guide", "Guide", "Explains, points and draws. You do the clicking; it never acts."),
)


class DropMarkWidget(QWidget):
    """Small brand Drop mark painted identically to the companion."""

    def __init__(self, size: int = 16, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = current_palette()
        c0, c1, c2 = pal.gradient_for(BuddyState.IDLE)
        grad = QLinearGradient(0, 0, self._size, self._size)
        grad.setColorAt(0.0, c0)
        grad.setColorAt(0.5, c1)
        grad.setColorAt(1.0, c2)
        p.setBrush(grad)
        p.setPen(QPen(QColor(255, 255, 255, 230), 1.0))
        p.drawPath(drop_painter_path(float(self._size)))
        p.end()


class StatusDot(QWidget):
    """6px status dot."""

    def __init__(self, color: QColor | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._color = color or current_palette().landed
        self.setFixedSize(8, 8)

    def set_color(self, color: QColor) -> None:
        if color != self._color:
            self._color = color
            self.update()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._color)
        p.drawEllipse(1, 1, 6, 6)
        p.end()


class StepGlyphWidget(QWidget):
    """16px status glyph for a step or recent task."""

    def __init__(self, status: str = "done", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._status = status
        self.setFixedSize(16, 16)

    def set_status(self, status: str) -> None:
        self._status = status
        self.update()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = current_palette()
        if self._status == "done":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(pal.canopy_soft)
            p.drawEllipse(0, 0, 16, 16)
            p.setPen(QPen(pal.canopy, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(4, 8, 7, 11)
            p.drawLine(7, 11, 12, 5)
        elif self._status == "active":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(pal.canopy_soft)
            p.drawEllipse(0, 0, 16, 16)
            p.setBrush(pal.canopy)
            p.drawEllipse(5, 5, 6, 6)
        elif self._status == "waiting":
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(pal.hold, 2.0))
            p.drawEllipse(2, 2, 12, 12)
        elif self._status == "failed":
            c = QColor(pal.cutaway)
            c.setAlphaF(0.16)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(c)
            p.drawEllipse(0, 0, 16, 16)
            p.setPen(QPen(pal.cutaway, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(5, 5, 11, 11)
            p.drawLine(11, 5, 5, 11)
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(pal.ink3, 1.0))
            p.drawEllipse(2, 2, 12, 12)
        p.end()


class CanopySwitch(QPushButton):
    """Custom Canopy-tinted toggle switch."""

    def __init__(self, checked: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(34, 20)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = current_palette()
        on = self.isChecked()
        track = QColor(pal.canopy) if on else QColor(pal.ink.red(), pal.ink.green(), pal.ink.blue(), 36)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track)
        p.drawRoundedRect(0, 1, 34, 18, 9.0, 9.0)
        knob_x = 17 if on else 2
        p.setBrush(QColor(255, 255, 255))
        p.drawEllipse(knob_x, 2, 16, 16)
        p.end()


class MicButton(QPushButton):
    """28px circular mic toggle matching PopoverView."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._listening = False
        self.setFixedSize(28, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_listening(self, on: bool) -> None:
        if on != self._listening:
            self._listening = on
            self.setToolTip("Stop listening" if on else "Talk")
            self.update()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = current_palette()
        if self._listening:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(pal.canopy)
            p.drawEllipse(1, 1, 26, 26)
            fg = QColor(255, 255, 255)
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(pal.canopy, 1.3))
            p.drawEllipse(1, 1, 26, 26)
            fg = pal.canopy
        # Minimal mic glyph
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        p.drawRoundedRect(QRectF(11.5, 7.0, 5.0, 8.5), 2.5, 2.5)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(fg, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        path = QPainterPath()
        path.arcMoveTo(QRectF(9.5, 10.5, 9.0, 7.5), 180)
        path.arcTo(QRectF(9.5, 10.5, 9.0, 7.5), 180, 180)
        p.drawPath(path)
        p.drawLine(QPoint(14, 18), QPoint(14, 21))
        p.drawLine(QPoint(11, 21), QPoint(17, 21))
        p.end()


class PopoverWindow(QWidget):
    """360px-wide tray popover matching Freefall's macOS PopoverView."""

    ask_submitted = Signal(str)
    mic_toggled = Signal()
    live_toggled = Signal(bool)
    capture_visibility_toggled = Signal(bool)
    mode_selected = Signal(str)
    stop_clicked = Signal()
    retry_clicked = Signal()
    answer_copied = Signal()
    answer_inserted = Signal()
    answer_dismissed = Signal()
    open_settings_requested = Signal(str)  # optional pane name
    open_history_requested = Signal()
    quit_requested = Signal()

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(360)
        self._exclude_capture = True
        self._mode_buttons: dict[str, QPushButton] = {}
        self._current_mode = "dry-run"
        self._drive_consent = False
        self._deactivated_at = 0.0
        self._shown_at = 0.0
        self._drag_pos: QPoint | None = None
        self._custom_pos: QPoint | None = None
        self._build_ui()
        self._apply_theme()

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(500)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)
        self._active_task: TaskRecord | None = None

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.card = QFrame()
        self.card.setObjectName("PopoverCard")
        outer.addWidget(self.card)

        root = QVBoxLayout(self.card)
        root.setContentsMargins(14, 12, 14, 10)
        root.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        hdr.addWidget(DropMarkWidget(16))
        self.title_lbl = QLabel("ItsYours")
        self.title_lbl.setObjectName("Headline")
        hdr.addWidget(self.title_lbl)
        hdr.addStretch(1)
        self.status_dot = StatusDot()
        hdr.addWidget(self.status_dot)
        self.status_lbl = QLabel("Not connected")
        self.status_lbl.setObjectName("Caption")
        hdr.addWidget(self.status_lbl)
        self.gear_btn = QPushButton("⚙")
        self.gear_btn.setObjectName("IconBtn")
        self.gear_btn.setToolTip("Settings")
        self.gear_btn.setFixedSize(24, 24)
        self.gear_btn.clicked.connect(lambda: self.open_settings_requested.emit("General"))
        hdr.addWidget(self.gear_btn)
        root.addLayout(hdr)

        # Brain problem / retry row
        self.brain_box = QFrame()
        self.brain_box.setObjectName("SunkenCard")
        bb_lay = QHBoxLayout(self.brain_box)
        bb_lay.setContentsMargins(10, 8, 10, 8)
        self.brain_note_lbl = QLabel()
        self.brain_note_lbl.setWordWrap(True)
        self.brain_note_lbl.setObjectName("Callout")
        bb_lay.addWidget(self.brain_note_lbl, 1)
        self.retry_btn = QPushButton("Retry")
        self.retry_btn.setObjectName("LinkBtn")
        self.retry_btn.clicked.connect(self.retry_clicked.emit)
        bb_lay.addWidget(self.retry_btn)
        self.brain_box.hide()
        root.addWidget(self.brain_box)

        # Sending status line
        sending_row = QHBoxLayout()
        sending_row.setSpacing(6)
        self.sending_dot = StatusDot()
        sending_row.addWidget(self.sending_dot)
        self.sending_lbl = QLabel("Ready to stream")
        self.sending_lbl.setObjectName("Callout")
        self.sending_lbl.setWordWrap(True)
        sending_row.addWidget(self.sending_lbl, 1)
        self.sending_wrap = QWidget()
        self.sending_wrap.setLayout(sending_row)
        sending_row.setContentsMargins(0, 0, 0, 0)
        self.sending_wrap.hide()
        root.addWidget(self.sending_wrap)

        # Model key offer banner
        self.offer_box = QFrame()
        self.offer_box.setObjectName("OfferCard")
        ob_lay = QVBoxLayout(self.offer_box)
        ob_lay.setContentsMargins(10, 8, 10, 8)
        ob_lay.setSpacing(6)
        self.offer_lbl = QLabel()
        self.offer_lbl.setWordWrap(True)
        self.offer_lbl.setObjectName("Callout")
        ob_lay.addWidget(self.offer_lbl)
        ob_btns = QHBoxLayout()
        self.offer_primary = QPushButton("Add API key")
        self.offer_primary.setObjectName("PrimaryBtn")
        self.offer_primary.clicked.connect(lambda: self.open_settings_requested.emit("Models"))
        ob_btns.addWidget(self.offer_primary)
        self.offer_other = QPushButton("Other models")
        self.offer_other.setObjectName("LinkBtn")
        self.offer_other.clicked.connect(lambda: self.open_settings_requested.emit("Models"))
        ob_btns.addWidget(self.offer_other)
        ob_btns.addStretch(1)
        ob_lay.addLayout(ob_btns)
        self.offer_box.hide()
        root.addWidget(self.offer_box)

        # Ask Field
        self.ask_box = QFrame()
        self.ask_box.setObjectName("AskField")
        self.ask_box.setFixedHeight(40)
        ask_lay = QHBoxLayout(self.ask_box)
        ask_lay.setContentsMargins(6, 4, 8, 4)
        ask_lay.setSpacing(8)
        self.mic_btn = MicButton()
        self.mic_btn.clicked.connect(self.mic_toggled.emit)
        ask_lay.addWidget(self.mic_btn)
        self.ask_input = QLineEdit()
        self.ask_input.setObjectName("AskInput")
        self.ask_input.setPlaceholderText("Ask ItsYours to do something")
        self.ask_input.returnPressed.connect(self._submit_ask)
        ask_lay.addWidget(self.ask_input, 1)
        root.addWidget(self.ask_box)

        # Talk hint
        hint_row = QHBoxLayout()
        hint_row.setSpacing(4)
        self.talk_lbl = QLabel("Hold Ctrl+Shift+Space to talk")
        self.talk_lbl.setObjectName("Caption")
        hint_row.addWidget(self.talk_lbl)
        hint_row.addStretch(1)
        instant_lbl = QLabel('Instant: "scroll down"')
        instant_lbl.setObjectName("Muted")
        hint_row.addWidget(instant_lbl)
        root.addLayout(hint_row)

        # Live Toggle
        live_row = QHBoxLayout()
        live_row.setSpacing(8)
        self.live_dot = StatusDot()
        live_row.addWidget(self.live_dot)
        live_text_col = QVBoxLayout()
        live_text_col.setSpacing(0)
        live_title = QLabel("Live")
        live_title.setObjectName("LabelBold")
        live_text_col.addWidget(live_title)
        self.live_sub_lbl = QLabel("Talk while it watches and acts")
        self.live_sub_lbl.setObjectName("Caption")
        live_text_col.addWidget(self.live_sub_lbl)
        live_row.addLayout(live_text_col, 1)
        self.live_switch = CanopySwitch(False)
        self.live_switch.toggled.connect(self.live_toggled.emit)
        live_row.addWidget(self.live_switch)
        root.addLayout(live_row)

        # Screenshot visibility toggle
        vis_row = QHBoxLayout()
        vis_row.setSpacing(8)
        vis_title = QLabel("Show in screenshots")
        vis_title.setObjectName("LabelBold")
        vis_sub = QLabel("Off hides ItsYours in PrtSc")
        vis_sub.setObjectName("Caption")
        vis_col = QVBoxLayout()
        vis_col.setSpacing(0)
        vis_col.addWidget(vis_title)
        vis_col.addWidget(vis_sub)
        vis_row.addLayout(vis_col, 1)
        self.capture_switch = CanopySwitch(False)
        self.capture_switch.toggled.connect(self.capture_visibility_toggled.emit)
        vis_row.addWidget(self.capture_switch)
        root.addLayout(vis_row)

        # 4-mode segmented control
        self.mode_track = QFrame()
        self.mode_track.setObjectName("ModeTrack")
        mt_lay = QHBoxLayout(self.mode_track)
        mt_lay.setContentsMargins(2, 2, 2, 2)
        mt_lay.setSpacing(2)
        for key, title, tip in MODE_INFO:
            btn = QPushButton(title)
            btn.setCheckable(True)
            btn.setObjectName("ModeBtn")
            btn.setFixedHeight(24)
            btn.setToolTip(tip)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, m=key: self.mode_selected.emit(m))
            mt_lay.addWidget(btn, 1)
            self._mode_buttons[key] = btn
        root.addWidget(self.mode_track)

        self.mode_note_lbl = QLabel(MODE_INFO[0][2])
        self.mode_note_lbl.setObjectName("Callout")
        self.mode_note_lbl.setWordWrap(True)
        root.addWidget(self.mode_note_lbl)

        # Answer Card (collapsible)
        self.answer_box = QFrame()
        self.answer_box.setObjectName("SunkenCard")
        ans_lay = QVBoxLayout(self.answer_box)
        ans_lay.setContentsMargins(10, 10, 10, 10)
        ans_lay.setSpacing(6)
        ans_hdr = QHBoxLayout()
        ans_title = QLabel("Answer")
        ans_title.setObjectName("Muted")
        ans_hdr.addWidget(ans_title)
        ans_hdr.addStretch(1)
        ans_dismiss = QPushButton("Dismiss")
        ans_dismiss.setObjectName("LinkBtn")
        ans_dismiss.clicked.connect(self.answer_dismissed.emit)
        ans_hdr.addWidget(ans_dismiss)
        ans_lay.addLayout(ans_hdr)
        self.answer_lbl = QLabel()
        self.answer_lbl.setWordWrap(True)
        self.answer_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.answer_lbl.setObjectName("Body")
        ans_lay.addWidget(self.answer_lbl)
        ans_btns = QHBoxLayout()
        self.copy_ans_btn = QPushButton("Copy")
        self.copy_ans_btn.setObjectName("SecondaryBtn")
        self.copy_ans_btn.clicked.connect(self.answer_copied.emit)
        ans_btns.addWidget(self.copy_ans_btn)
        self.insert_ans_btn = QPushButton("Insert")
        self.insert_ans_btn.setObjectName("SecondaryBtn")
        self.insert_ans_btn.setToolTip("Types the answer into the focused field through safety checks.")
        self.insert_ans_btn.clicked.connect(self.answer_inserted.emit)
        ans_btns.addWidget(self.insert_ans_btn)
        ans_btns.addStretch(1)
        self.answer_note_lbl = QLabel()
        self.answer_note_lbl.setObjectName("Caption")
        ans_btns.addWidget(self.answer_note_lbl)
        ans_lay.addLayout(ans_btns)
        self.answer_box.hide()
        root.addWidget(self.answer_box)

        # Current Task ("Now") Card
        self.now_wrap = QWidget()
        nw_lay = QVBoxLayout(self.now_wrap)
        nw_lay.setContentsMargins(0, 2, 0, 2)
        nw_lay.setSpacing(4)
        now_sec = QLabel("Now")
        now_sec.setObjectName("Muted")
        nw_lay.addWidget(now_sec)
        self.now_box = QFrame()
        self.now_box.setObjectName("SunkenCard")
        nb_lay = QVBoxLayout(self.now_box)
        nb_lay.setContentsMargins(10, 8, 10, 8)
        nb_lay.setSpacing(6)
        now_hdr = QHBoxLayout()
        self.now_title_lbl = QLabel()
        self.now_title_lbl.setObjectName("Headline")
        self.now_title_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        now_hdr.addWidget(self.now_title_lbl, 1)
        self.now_elapsed_lbl = QLabel("0:00")
        self.now_elapsed_lbl.setObjectName("Mono")
        now_hdr.addWidget(self.now_elapsed_lbl)
        self.stop_btn = QPushButton("■ Stop")
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.clicked.connect(self.stop_clicked.emit)
        now_hdr.addWidget(self.stop_btn)
        nb_lay.addLayout(now_hdr)
        self.now_steps_lay = QVBoxLayout()
        self.now_steps_lay.setSpacing(3)
        nb_lay.addLayout(self.now_steps_lay)
        nw_lay.addWidget(self.now_box)
        self.now_wrap.hide()
        root.addWidget(self.now_wrap)

        # Divider + Recent Tasks
        div1 = QFrame()
        div1.setFrameShape(QFrame.Shape.HLine)
        div1.setObjectName("Hairline")
        root.addWidget(div1)

        rec_hdr = QHBoxLayout()
        rec_lbl = QLabel("Recent")
        rec_lbl.setObjectName("Muted")
        rec_hdr.addWidget(rec_lbl)
        rec_hdr.addStretch(1)
        see_all = QPushButton("See all")
        see_all.setObjectName("LinkBtn")
        see_all.clicked.connect(self.open_history_requested.emit)
        rec_hdr.addWidget(see_all)
        root.addLayout(rec_hdr)

        self.recent_lay = QVBoxLayout()
        self.recent_lay.setSpacing(4)
        root.addLayout(self.recent_lay)

        # Footer
        div2 = QFrame()
        div2.setFrameShape(QFrame.Shape.HLine)
        div2.setObjectName("Hairline")
        root.addWidget(div2)

        ftr = QHBoxLayout()
        ftr.setSpacing(14)
        hist_btn = QPushButton("History")
        hist_btn.setObjectName("LinkBtn")
        hist_btn.clicked.connect(self.open_history_requested.emit)
        ftr.addWidget(hist_btn)
        sett_btn = QPushButton("Settings")
        sett_btn.setObjectName("LinkBtn")
        sett_btn.clicked.connect(lambda: self.open_settings_requested.emit("General"))
        ftr.addWidget(sett_btn)
        ftr.addStretch(1)
        quit_btn = QPushButton("Quit")
        quit_btn.setObjectName("LinkBtn")
        quit_btn.clicked.connect(self.quit_requested.emit)
        ftr.addWidget(quit_btn)
        root.addLayout(ftr)

    def _submit_ask(self) -> None:
        text = self.ask_input.text().strip()
        if not text:
            return
        self.ask_input.clear()
        self.ask_submitted.emit(text)

    def set_visible_to_capture(self, on: bool) -> None:
        self._exclude_capture = not on
        _apply_capture_visibility(self, on)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._shown_at = time.monotonic()
        self.set_visible_to_capture(not self._exclude_capture)

    def changeEvent(self, event: Any) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowDeactivate and self.isVisible():
            if self.in_show_grace():
                return
            self._deactivated_at = time.monotonic()
            self.hide()

    def in_show_grace(self, window_s: float = 0.45) -> bool:
        return (time.monotonic() - self._shown_at) < window_s

    def was_just_deactivated(self, window_s: float = 0.25) -> bool:
        return (time.monotonic() - self._deactivated_at) < window_s

    def anchor_near_tray(self) -> None:
        self.adjustSize()
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        w = max(self.width(), self.sizeHint().width(), 360)
        h = max(self.height(), self.sizeHint().height())
        if self._custom_pos is not None:
            x = min(max(avail.left() + 8, self._custom_pos.x()), avail.right() - w - 8)
            y = min(max(avail.top() + 8, self._custom_pos.y()), avail.bottom() - h - 8)
            self.move(x, y)
            return
        x = min(max(avail.left() + 8, avail.right() - w - 12), avail.right() - w - 8)
        y = min(max(avail.top() + 8, avail.bottom() - h - 64), avail.bottom() - h - 8)
        self.move(x, y)

    def _clamp_to_screen(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        w = max(self.width(), 1)
        h = max(self.height(), 1)
        x = min(max(avail.left() + 8, self.x()), avail.right() - w - 8)
        y = min(max(avail.top() + 8, self.y()), avail.bottom() - h - 8)
        if x != self.x() or y != self.y():
            self.move(x, y)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if self.isVisible():
            self._clamp_to_screen()

    def ensure_topmost(self) -> None:
        if sys.platform != "win32" or not self.isVisible():
            return
        from .overlay import _is_system_capture_foreground

        if _is_system_capture_foreground():
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SetWindowPos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = wintypes.BOOL
            user32.SetWindowPos(wintypes.HWND(int(self.winId())), wintypes.HWND(-1), 0, 0, 0, 0, 0x0013)
        except Exception:
            pass

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            pos = event.globalPosition().toPoint() - self._drag_pos
            self._custom_pos = pos
            self.move(pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_pos is not None:
            self._drag_pos = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    # ------------------------------------------------------------------ State updates

    def set_connection_status(self, status: str, detail: str = "", sending_text: str = "") -> None:
        pal = current_palette()
        if status == "connected":
            self.brain_box.hide()
            self.sending_dot.set_color(pal.canopy)
            self.sending_lbl.setText(sending_text or "Connected")
            self.sending_wrap.show()
        else:
            self.sending_wrap.hide()
            if detail:
                self.brain_note_lbl.setText(detail)
                self.retry_btn.setVisible(status == "unreachable")
                self.brain_box.show()
            else:
                self.brain_box.hide()

        if status == "off":
            self.status_lbl.setText("Not connected")
            self.status_dot.set_color(pal.ink3)
        elif status == "connecting":
            self.status_lbl.setText("Connecting")
            self.status_dot.set_color(pal.hold)
        elif status == "unreachable":
            self.status_lbl.setText("Not reachable")
            self.status_dot.set_color(pal.cutaway)

    def set_activity_state(self, state: BuddyState, text: str = "") -> None:
        pal = current_palette()
        if state == BuddyState.IDLE:
            self.status_lbl.setText("Ready")
            self.status_dot.set_color(pal.landed)
        else:
            self.status_lbl.setText(text or state.word)
            self.status_dot.set_color(pal.dot_for(state))

    def set_listening(self, on: bool) -> None:
        self.mic_btn.set_listening(on)

    def set_live(self, on: bool, detail: str = "") -> None:
        pal = current_palette()
        self.live_switch.blockSignals(True)
        self.live_switch.setChecked(on)
        self.live_switch.blockSignals(False)
        self.live_dot.set_color(pal.canopy if on else pal.ink3)
        self.live_sub_lbl.setText(detail if on and detail else ("Listening and watching" if on else "Talk while it watches and acts"))

    def apply_settings(self, settings: AppSettings, *, has_key: bool) -> None:
        self._current_mode = settings.effective_mode()
        self._drive_consent = settings.drive_consent
        self.capture_switch.blockSignals(True)
        self.capture_switch.setChecked(settings.let_model_see_freefall)
        self.capture_switch.blockSignals(False)
        self.talk_lbl.setText(f"Hold {settings.talk_shortcut} to talk")
        for key, _title, tip in MODE_INFO:
            btn = self._mode_buttons[key]
            checked = key == self._current_mode
            btn.setChecked(checked)
            disabled = key == "drive" and not settings.drive_consent
            btn.setEnabled(not disabled)
            btn.setToolTip("Turn on Allow Drive mode in Settings > Safety first" if disabled else tip)
        p = provider_for(settings.provider)
        if p.scripted and self._current_mode != "guide":
            self.mode_note_lbl.setText("The Demo model always runs as a dry run (or Guide): it plans and clicks nothing.")
        else:
            note = next((tip for k, _t, tip in MODE_INFO if k == self._current_mode), "")
            self.mode_note_lbl.setText(note)

        if p.key_account and not has_key:
            self.offer_lbl.setText(f"{p.name} needs {p.key_account}. Add it in Settings > Models or pick another model.")
            self.offer_primary.setText(f"Add {p.name} key")
            self.offer_box.show()
        elif p.scripted:
            self.offer_lbl.setText("Demo mode plans without an API key. Add a Gemini or OpenRouter key when ready.")
            self.offer_primary.setText("Configure model")
            self.offer_box.show()
        else:
            self.offer_box.hide()
        self.adjustSize()

    def set_answer(self, text: str | None, note: str = "") -> None:
        if not text:
            self.answer_box.hide()
        else:
            self.answer_lbl.setText(text)
            self.answer_note_lbl.setText(note)
            self.answer_box.show()
        self.adjustSize()

    def set_current_task(self, task: TaskRecord | None) -> None:
        self._active_task = task
        while self.now_steps_lay.count():
            child = self.now_steps_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        if task is None:
            self._elapsed_timer.stop()
            self.now_wrap.hide()
            self.adjustSize()
            return
        self.now_title_lbl.setText(task.title)
        self._tick_elapsed()
        self._elapsed_timer.start()
        for step in task.steps[-5:]:
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addWidget(StepGlyphWidget(step.status))
            lbl = QLabel(step.text)
            lbl.setObjectName("Body")
            row.addWidget(lbl, 1)
            if step.total_ms > 0:
                ms_lbl = QLabel(f"{step.total_ms / 1000.0:.1f} s")
                ms_lbl.setObjectName("Mono")
                row.addWidget(ms_lbl)
            holder = QWidget()
            holder.setLayout(row)
            row.setContentsMargins(0, 0, 0, 0)
            self.now_steps_lay.addWidget(holder)
        self.now_wrap.show()
        self.adjustSize()

    def _tick_elapsed(self) -> None:
        if self._active_task is None:
            return
        s = int(self._active_task.duration)
        self.now_elapsed_lbl.setText(f"{s // 60}:{s % 60:02d}")

    def set_recent_tasks(self, tasks: list[TaskRecord]) -> None:
        while self.recent_lay.count():
            child = self.recent_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        finished = [t for t in tasks if t.state in ("done", "stopped")][:3]
        if not finished:
            empty = QLabel("Nothing yet. Ask for something above.")
            empty.setObjectName("Callout")
            self.recent_lay.addWidget(empty)
        else:
            for t in finished:
                row = QHBoxLayout()
                row.setSpacing(8)
                row.addWidget(StepGlyphWidget("done" if t.landed else "failed"))
                title = QLabel(t.title)
                title.setObjectName("Body")
                row.addWidget(title, 1)
                dur = QLabel(format_duration(t.duration))
                dur.setObjectName("Mono")
                row.addWidget(dur)
                ago = QLabel(format_ago(t.started))
                ago.setObjectName("Caption")
                row.addWidget(ago)
                holder = QWidget()
                holder.setLayout(row)
                row.setContentsMargins(0, 2, 0, 2)
                self.recent_lay.addWidget(holder)
        self.adjustSize()

    def _apply_theme(self) -> None:
        pal = current_palette()
        self.setStyleSheet(
            f"""
            QFrame#PopoverCard {{
                background: {pal.surface.name()};
                border: 1px solid rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},38);
                border-radius: 14px;
            }}
            QFrame#SunkenCard {{
                background: {pal.surface_sunken.name()};
                border-radius: 10px;
            }}
            QFrame#OfferCard {{
                background: {pal.surface_sunken.name()};
                border: 1px solid {pal.hold.name()};
                border-radius: 10px;
            }}
            QFrame#AskField {{
                background: {pal.surface_sunken.name()};
                border: 1px solid rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},32);
                border-radius: 8px;
            }}
            QLineEdit#AskInput {{
                background: transparent;
                border: none;
                color: {pal.ink.name()};
                font-size: 13px;
            }}
            QFrame#ModeTrack {{
                background: {pal.surface_sunken.name()};
                border-radius: 9px;
            }}
            QPushButton#ModeBtn {{
                background: transparent;
                border: none;
                border-radius: 7px;
                color: {pal.ink.name()};
                font-size: 12px;
            }}
            QPushButton#ModeBtn:checked {{
                background: {pal.surface.name()};
                font-weight: 600;
            }}
            QPushButton#ModeBtn:disabled {{
                color: {pal.ink3.name()};
            }}
            QLabel#Headline {{ color: {pal.ink.name()}; font-size: 13px; font-weight: 600; }}
            QLabel#LabelBold {{ color: {pal.ink.name()}; font-size: 12px; font-weight: 600; }}
            QLabel#Body {{ color: {pal.ink.name()}; font-size: 13px; }}
            QLabel#Callout {{ color: {pal.ink2.name()}; font-size: 12px; }}
            QLabel#Caption {{ color: {pal.ink2.name()}; font-size: 11px; font-weight: 500; }}
            QLabel#Muted {{ color: {pal.ink3.name()}; font-size: 11px; font-weight: 500; }}
            QLabel#Mono {{ color: {pal.ink2.name()}; font-family: Consolas; font-size: 11px; }}
            QPushButton#LinkBtn {{
                background: transparent;
                border: none;
                color: {pal.ink2.name()};
                font-size: 12px;
                padding: 2px 4px;
            }}
            QPushButton#LinkBtn:hover {{ color: {pal.ink.name()}; }}
            QPushButton#IconBtn {{
                background: transparent;
                border: none;
                color: {pal.ink2.name()};
                font-size: 14px;
            }}
            QPushButton#IconBtn:hover {{ color: {pal.ink.name()}; }}
            QPushButton#PrimaryBtn {{
                background: {pal.canopy.name()};
                color: #FFFFFF;
                border: none;
                border-radius: 7px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#SecondaryBtn {{
                background: {pal.surface.name()};
                color: {pal.ink.name()};
                border: 1px solid rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},45);
                border-radius: 7px;
                padding: 4px 12px;
                font-size: 12px;
                font-weight: 500;
            }}
            QPushButton#StopBtn {{
                background: {pal.surface.name()};
                color: {pal.cutaway.name()};
                border: 1px solid rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},45);
                border-radius: 11px;
                padding: 2px 8px;
                font-size: 11px;
                font-weight: 600;
            }}
            QFrame#Hairline {{
                background: rgba({pal.ink.red()},{pal.ink.green()},{pal.ink.blue()},24);
                max-height: 1px;
            }}
            """
        )


class FloatingIconWindow(QWidget):
    """Small always-on-top floating icon to toggle the popover without using the tray."""

    clicked = Signal()
    context_menu_requested = Signal(QPoint)

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(42, 42)
        self.setToolTip("ItsYours — Click to open, drag to move")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._exclude_capture = True
        self._status_color = current_palette().canopy
        self._press_pos: QPoint | None = None
        self._drag_offset: QPoint | None = None
        self._dragged = False

    def set_status_color(self, color: QColor) -> None:
        if color != self._status_color:
            self._status_color = color
            self.update()
        self.ensure_topmost()

    def ensure_topmost(self) -> None:
        if sys.platform != "win32" or not self.isVisible():
            return
        from .overlay import _is_system_capture_foreground

        if _is_system_capture_foreground():
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SetWindowPos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = wintypes.BOOL
            user32.SetWindowPos(wintypes.HWND(int(self.winId())), wintypes.HWND(-1), 0, 0, 0, 0, 0x0013)
        except Exception:
            pass

    def set_visible_to_capture(self, on: bool) -> None:
        self._exclude_capture = not on
        _apply_capture_visibility(self, on)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self.set_visible_to_capture(not self._exclude_capture)
        self.ensure_topmost()

    def anchor_near_tray(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = avail.right() - self.width() - 14
        y = avail.bottom() - self.height() - 14
        self.move(max(avail.left() + 8, x), max(avail.top() + 8, y))

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.globalPosition().toPoint()
            self._drag_offset = self._press_pos - self.frameGeometry().topLeft()
            self._dragged = False
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton:
            self.context_menu_requested.emit(event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._press_pos is not None and self._drag_offset is not None:
            cur = event.globalPosition().toPoint()
            if (cur - self._press_pos).manhattanLength() > 5:
                self._dragged = True
            if self._dragged:
                self.move(cur - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            was_dragged = self._dragged
            self._press_pos = None
            self._drag_offset = None
            self._dragged = False
            if not was_dragged:
                self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = current_palette()

        # Circular pill background
        p.setBrush(pal.surface)
        p.setPen(QPen(QColor(pal.ink.red(), pal.ink.green(), pal.ink.blue(), 42), 1.2))
        p.drawEllipse(QRectF(2, 2, 38, 38))

        # Centered Drop mark (20x20)
        p.save()
        p.translate(11, 11)
        c0, c1, c2 = pal.gradient_for(BuddyState.IDLE)
        grad = QLinearGradient(0, 0, 20, 20)
        grad.setColorAt(0.0, c0)
        grad.setColorAt(0.5, c1)
        grad.setColorAt(1.0, c2)
        p.setBrush(grad)
        p.setPen(QPen(QColor(255, 255, 255, 230), 1.0))
        p.drawPath(drop_painter_path(20.0))
        p.restore()

        # Small status dot at bottom-right
        p.setBrush(self._status_color)
        p.setPen(QPen(pal.surface, 1.5))
        p.drawEllipse(QRectF(28, 28, 9, 9))
        p.end()
