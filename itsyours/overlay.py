"""Transparent per-monitor PySide6 overlay: Buddy companion, ink drawings, pills, and cards."""

from __future__ import annotations

import ctypes
import math
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QScreen,
)
from PySide6.QtWidgets import QWidget

from .theme import (
    BREATH_PERIOD_S,
    BUDDY_REST_OFFSET,
    BUDDY_SIZE,
    BUDDY_TIP_TO_CENTER,
    PILL_GAP,
    BuddyState,
    Flight,
    Palette,
    current_palette,
    drop_painter_path,
    parse_draw_color,
)

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

GUIDE_INK_SECONDS = 6.0
MAX_INK_ITEMS = 24
MAX_KEPT_ITEMS = 8


@dataclass
class Bubble:
    text: str
    style: str  # "say" | "transcript"
    start: float

    def visible_chars(self, now: float) -> int:
        if self.style != "say":
            return len(self.text)
        per = min(0.022, 0.9 / max(1, len(self.text)))
        return min(len(self.text), max(0, int((now - self.start) / per)))

    def opacity(self, now: float) -> float:
        if self.style != "say":
            return 1.0
        typed = min(0.9, 0.022 * len(self.text))
        words = len(self.text.split())
        fade_start = self.start + typed + 3.0 + 0.04 * words
        if now < fade_start:
            return 1.0
        return max(0.0, 1.0 - (now - fade_start) / 0.4)

    def expired(self, now: float) -> bool:
        return self.style == "say" and self.opacity(now) <= 0.0


@dataclass
class ConfirmPrompt:
    confirm_id: str
    summary: str
    total: float
    start: float
    paused_for: float = 0.0
    hover_start: float | None = None

    def remaining(self, now: float) -> float:
        paused = self.paused_for + ((now - self.hover_start) if self.hover_start is not None else 0.0)
        return max(0.0, self.total - (now - self.start - paused))


@dataclass
class InkItem:
    id: str
    shape: str  # circle | box | highlight | rect | ellipse | line | arrow | stroke | pen | marker | step | label | card | text | answer
    rect: QRectF  # global screen coords
    color: QColor
    until: float  # inf when keep=True
    start: float
    name: str | None = None
    text: str | None = None
    end: QPointF | None = None
    points: list[QPointF] = field(default_factory=list)
    step_num: int | None = None
    line_width: float = 3.0
    straight: bool = False
    keep: bool = False
    duration: float = 0.45
    fade: float = 0.8

    def opacity(self, now: float) -> float:
        if self.keep or math.isinf(self.until):
            return 1.0
        if now >= self.until:
            return 0.0
        rem = self.until - now
        if self.fade <= 0 or rem >= self.fade:
            return 1.0
        return max(0.0, min(1.0, rem / self.fade))


class BuddyModel:
    """Observable 60 Hz animation & overlay state (screen pixel coordinates)."""

    def __init__(self, initial_pointer: QPointF | None = None) -> None:
        p = initial_pointer if initial_pointer is not None else QPointF(400.0, 300.0)
        self.state: BuddyState = BuddyState.IDLE
        self.label_text: str = ""
        self.tip: QPointF = QPointF(p.x() + BUDDY_REST_OFFSET.x(), p.y() + BUDDY_REST_OFFSET.y())
        self.tilt: float = 0.0
        self.scale: float = 1.0
        self.breath: float = 0.0
        self.trail: list[tuple[QPointF, float, float]] = []
        self.shake: float = 0.0
        self.time: float = time.monotonic()

        self.bubble: Bubble | None = None
        self.confirm: ConfirmPrompt | None = None
        self.mic_level: float = 0.0
        self._raw_mic: float = 0.0
        self.ink: list[InkItem] = []
        self.paused_drawing: bool = False
        self._visible: bool = True
        self.follow_pointer: bool = True
        self.cursor_speed: str = "normal"
        self.bounds: QRectF | None = None

        self.burst_start: float | None = None
        self.ripple: tuple[QPointF, float] | None = None
        self.flight: Flight | None = None
        self.hold_until: float | None = None
        self._trace: tuple[list[QPointF], float, float] | None = None
        self._last_advance: float = 0.0
        self._error_start: float | None = None
        self._state_reset: float | None = None
        self._landing: list[tuple[float, Callable[[], None]]] = []

        self.on_stop: Callable[[], None] | None = None
        self.on_confirm: Callable[[str, bool], None] | None = None
        self.on_draw_event: Callable[[str, list[str], str], None] | None = None
        self.on_wake: Callable[[], None] | None = None

    @property
    def visible(self) -> bool:
        return self._visible

    @visible.setter
    def visible(self, value: bool) -> None:
        val = bool(value)
        if val == self._visible:
            return
        self._visible = val
        self._wake()

    def _wake(self) -> None:
        if self.on_wake is not None:
            self.on_wake()

    def has_active_visuals(self) -> bool:
        return (
            self._visible
            or self.state != BuddyState.IDLE
            or self.bubble is not None
            or self.confirm is not None
            or bool(self.ink)
            or self.ripple is not None
            or self.flight is not None
            or self.hold_until is not None
            or self.burst_start is not None
            or self._trace is not None
            or self._error_start is not None
            or self._state_reset is not None
            or bool(self._landing)
        )

    def preferred_tick_ms(self) -> int:
        if (
            self.state == BuddyState.IDLE
            and not self.follow_pointer
            and self.bubble is None
            and self.confirm is None
            and not self.ink
            and self.ripple is None
            and self.flight is None
            and self.hold_until is None
            and self.burst_start is None
            and self._trace is None
            and self._error_start is None
            and self._state_reset is None
            and not self._landing
        ):
            return 100
        return 16

    @staticmethod
    def now() -> float:
        return time.monotonic()

    def set_label(self, label: str, detail: str | None = None) -> None:
        s = BuddyState.from_label(label)
        text = (detail or label)[:28] if s == BuddyState.WORKING else ("" if s == BuddyState.IDLE else label)
        self.set_state(s, text=text)

    def set_state(self, s: BuddyState, text: str | None = None) -> None:
        now = self.now()
        self.state = s
        self.label_text = s.word if text is None else text
        self._error_start = now if s == BuddyState.ERROR else None
        if s == BuddyState.DONE:
            self.burst_start = now
        self._state_reset = (now + 4.0) if s in (BuddyState.ERROR, BuddyState.DONE) else None
        if s != BuddyState.WAITING and self.confirm is not None:
            c = self.confirm
            self.confirm = None
            if self.on_confirm is not None:
                self.on_confirm(c.confirm_id, False)
        self._wake()

    def show_error(self, text: str) -> None:
        self.set_state(BuddyState.ERROR, text=text[:40])

    def say(self, text: str) -> None:
        self.bubble = Bubble(text=text, style="say", start=self.now())
        self._wake()

    def transcript(self, text: str) -> None:
        self.bubble = Bubble(text=text, style="transcript", start=self.now())
        self._wake()

    def request_confirm(self, confirm_id: str, summary: str, countdown_s: float) -> None:
        self.confirm = ConfirmPrompt(
            confirm_id=confirm_id,
            summary=summary,
            total=max(1.0, float(countdown_s)),
            start=self.now(),
        )
        self.set_state(BuddyState.WAITING, text="Waiting for you")
        self._wake()

    def answer_confirm(self, approved: bool) -> None:
        c = self.confirm
        if c is None:
            return
        self.confirm = None
        if self.on_confirm is not None:
            self.on_confirm(c.confirm_id, approved)
        self.set_state(BuddyState.WORKING if approved else BuddyState.IDLE)

    def hover_confirm(self, inside: bool, now: float | None = None) -> None:
        c = self.confirm
        if c is None:
            return
        t = self.now() if now is None else now
        if inside and c.hover_start is None:
            c.hover_start = t
        elif not inside and c.hover_start is not None:
            c.paused_for += max(0.0, t - c.hover_start)
            c.hover_start = None

    def set_mic_level(self, level: float) -> None:
        self._raw_mic = min(1.0, max(0.0, float(level)))

    def add_ink(self, item: InkItem) -> tuple[bool, str | None]:
        if self.paused_drawing:
            return False, "draw_paused: the user turned drawing off"
        if item.name:
            self.ink = [x for x in self.ink if x.name != item.name]
        if item.keep and sum(1 for x in self.ink if x.keep) >= MAX_KEPT_ITEMS:
            return False, "draw_limit: too many kept drawings"
        while len(self.ink) >= MAX_INK_ITEMS:
            drop_idx = next((idx for idx, x in enumerate(self.ink) if not x.keep), None)
            if drop_idx is None:
                return False, "draw_limit: too many drawings on screen"
            self.ink.pop(drop_idx)
        self.ink.append(item)
        self._wake()
        return True, None

    def erase_named(self, name: str) -> bool:
        before = len(self.ink)
        self.ink = [x for x in self.ink if x.name != name]
        return len(self.ink) < before

    def erase_rect(self, rect: QRectF) -> int:
        before = len(self.ink)
        self.ink = [x for x in self.ink if not x.rect.intersects(rect)]
        return before - len(self.ink)

    def clear_ink(self, *, by_user: bool = False) -> None:
        names = [x.name for x in self.ink if x.name]
        had = bool(self.ink)
        self.ink.clear()
        self.hold_until = None
        self._trace = None
        if by_user and had and self.on_draw_event is not None:
            self.on_draw_event("cleared", names[:32], "user")

    def dismiss_ink(self, item_id: str, *, by_user: bool = True) -> None:
        target = next((x for x in self.ink if x.id == item_id), None)
        if target is None:
            return
        self.ink = [x for x in self.ink if x.id != item_id]
        if by_user and self.on_draw_event is not None:
            ids = [target.name] if target.name else []
            self.on_draw_event("dismissed", ids, "user")

    def set_drawing_paused(self, paused: bool) -> None:
        if paused == self.paused_drawing:
            return
        self.paused_drawing = paused
        if paused:
            self.clear_ink(by_user=False)
        if self.on_draw_event is not None:
            self.on_draw_event("paused" if paused else "resumed", [], "user")

    def fly(self, target: QPointF, then: Callable[[], None] | None = None) -> None:
        t = self.now()
        self.hold_until = None
        self.flight = Flight.plan(self.tip, target, t, speed_name=self.cursor_speed)
        if then is not None:
            self._landing.append((self.flight.start_time + self.flight.duration + 0.05, then))
        self._wake()

    def point_to(self, target: QPointF, hold_s: float = GUIDE_INK_SECONDS) -> None:
        self.fly(target)
        dur = self.flight.duration if self.flight else 0.0
        self.hold_until = self.now() + hold_s + dur

    def trace(self, points: list[QPointF], duration: float) -> float:
        if not points:
            return 0.0
        self.fly(points[0])
        t = self.now()
        begin = (self.flight.start_time + self.flight.duration if self.flight else t) + 0.05
        self._trace = (points, begin, max(0.1, duration))
        self.hold_until = begin + duration + 1.5
        return max(0.0, begin - t)

    def click_ripple(self, point: QPointF) -> None:
        self.ripple = (point, self.now())
        self._wake()

    def advance(self, pointer: QPointF, now: float | None = None) -> None:
        t = self.now() if now is None else now
        dt = (1.0 / 60.0) if self._last_advance == 0.0 else min(0.05, max(0.001, t - self._last_advance))
        self._last_advance = t
        self.time = t

        # Auto-reset error/done states after 4s
        if self._state_reset is not None and t >= self._state_reset:
            self._state_reset = None
            if self.state in (BuddyState.ERROR, BuddyState.DONE):
                self.state = BuddyState.IDLE
                self.label_text = ""

        # Confirm countdown timeout -> auto-deny
        if self.confirm is not None and self.confirm.remaining(t) <= 0.0:
            self.answer_confirm(False)

        # Bubble expiry
        if self.bubble is not None and self.bubble.expired(t):
            self.bubble = None

        # Burst & ripple expiry
        if self.burst_start is not None and (t - self.burst_start) > 0.7:
            self.burst_start = None
        if self.ripple is not None and (t - self.ripple[1]) > 0.65:
            self.ripple = None

        # Ink expiry
        if self.ink:
            self.ink = [item for item in self.ink if item.keep or math.isinf(item.until) or t < item.until]

        # Landing callbacks
        due = [cb for when, cb in self._landing if t >= when]
        if due:
            self._landing = [(when, cb) for when, cb in self._landing if t < when]
            for cb in due:
                try:
                    cb()
                except Exception:
                    pass

        # Mic smoothing
        self.mic_level += (self._raw_mic - self.mic_level) * min(1.0, dt * 16.0)

        # Position, tilt, scale, trail
        if self.flight is not None:
            pt, tilt, sc = self.flight.pose(t)
            self.tip = pt
            self.tilt = tilt
            self.scale = sc
            self.trail = self.flight.trail(t)
            if self.flight.finished(t):
                self.flight = None
                self.tilt = 0.0
                self.scale = 1.0
                self.trail = []
        elif self._trace is not None:
            pts, begin, dur = self._trace
            if t >= begin:
                u = min(1.0, (t - begin) / max(0.01, dur))
                pos = _sample_polyline(pts, u)
                self.tip = pos
                if u >= 1.0:
                    self._trace = None
        elif self.confirm is None and self.follow_pointer and (self.hold_until is None or t >= self.hold_until):
            self.hold_until = None
            target = QPointF(pointer.x() + BUDDY_REST_OFFSET.x(), pointer.y() + BUDDY_REST_OFFSET.y())
            k = min(1.0, dt * 10.0)
            self.tip = QPointF(
                self.tip.x() + (target.x() - self.tip.x()) * k,
                self.tip.y() + (target.y() - self.tip.y()) * k,
            )
            self.tilt *= 0.85
            self.scale = 1.0
            self.trail = []

        if self.bounds is not None:
            b = self.bounds
            self.tip = QPointF(
                min(max(b.left() + 12.0, self.tip.x()), b.right() - 42.0),
                min(max(b.top() + 12.0, self.tip.y()), b.bottom() - 42.0),
            )

        # Idle breath
        self.breath = 0.5 + 0.5 * math.sin(2.0 * math.pi * t / BREATH_PERIOD_S)

        # Error shake
        if self._error_start is not None:
            dt_err = t - self._error_start
            if dt_err < 0.4:
                self.shake = math.sin(dt_err * 45.0) * 4.0 * (1.0 - dt_err / 0.4)
            else:
                self.shake = 0.0
        else:
            self.shake = 0.0


def _sample_polyline(points: list[QPointF], u: float) -> QPointF:
    if len(points) == 1 or u <= 0.0:
        return points[0]
    if u >= 1.0:
        return points[-1]
    segs: list[float] = []
    total = 0.0
    for a, b in zip(points, points[1:]):
        d = math.hypot(b.x() - a.x(), b.y() - a.y())
        segs.append(d)
        total += d
    if total <= 0.001:
        return points[-1]
    target = u * total
    acc = 0.0
    for (a, b), d in zip(zip(points, points[1:]), segs):
        if acc + d >= target and d > 0:
            local = (target - acc) / d
            return QPointF(a.x() + (b.x() - a.x()) * local, a.y() + (b.y() - a.y()) * local)
        acc += d
    return points[-1]


# ---------------------------------------------------------------------------
# PySide6 Overlay Window
# ---------------------------------------------------------------------------


@dataclass
class _InteractiveZone:
    kind: str  # "stop" | "confirm_cancel" | "confirm_now" | "confirm_box" | "answer_copy" | "answer_dismiss" | "ink"
    rect: QRectF
    item_id: str = ""


def _is_system_capture_foreground() -> bool:
    """True when Windows Snipping Tool or a protected system overlay is active."""
    if sys.platform != "win32":
        return False
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return False
        hproc = kernel32.OpenProcess(0x1000, False, pid.value)
        if not hproc:
            return False
        try:
            buf = ctypes.create_unicode_buffer(260)
            sz = wintypes.DWORD(260)
            if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(sz)):
                stem = buf.value[: sz.value].rsplit("\\", 1)[-1].rsplit(".", 1)[0].lower()
                return stem in {"screenclippinghost", "snippingtool", "lockapp", "consent"}
        finally:
            kernel32.CloseHandle(hproc)
    except Exception:
        pass
    return False


class OverlayWindow(QWidget):
    """Per-screen transparent always-on-top click-through overlay."""

    def __init__(self, screen: QScreen, model: BuddyModel) -> None:
        super().__init__(None)
        self.screen_ref = screen
        self.model = model
        self.zones: list[_InteractiveZone] = []
        self._click_through = True
        self._exclude_capture = True

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.sync_geometry()

    def sync_geometry(self) -> None:
        geo = self.screen_ref.geometry()
        # Keep 1px clear at the bottom so Windows does not treat the topmost
        # overlay as a full-screen blocker suppressing the auto-hide taskbar.
        self.setGeometry(geo.adjusted(0, 0, 0, -1))

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._apply_win32_flags()

    def set_visible_to_capture(self, on: bool) -> None:
        self._exclude_capture = not on
        self._apply_capture_affinity()

    def _apply_capture_affinity(self) -> None:
        if sys.platform != "win32" or not self.isVisible():
            return
        try:
            hwnd = int(self.winId())
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SetWindowDisplayAffinity(hwnd, WDA_NONE if not self._exclude_capture else WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass

    def _apply_win32_flags(self) -> None:
        if sys.platform != "win32":
            return
        try:
            hwnd = int(self.winId())
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            ex |= WS_EX_LAYERED | WS_EX_NOACTIVATE
            if self._click_through:
                ex |= WS_EX_TRANSPARENT
            else:
                ex &= ~WS_EX_TRANSPARENT
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
            user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0013)  # HWND_TOPMOST | NOMOVE | NOSIZE | NOACTIVATE
        except Exception:
            pass
        self._apply_capture_affinity()

    def ensure_topmost(self) -> None:
        if sys.platform != "win32" or not self.isVisible() or _is_system_capture_foreground():
            return
        try:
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

    def set_click_through(self, on: bool) -> None:
        if on == self._click_through:
            return
        self._click_through = on
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on)
        self._apply_win32_flags()

    def update_hit_test(self, global_cursor: QPointF) -> None:
        local = QPointF(global_cursor.x() - self.geometry().x(), global_cursor.y() - self.geometry().y())
        hit = any(z.rect.contains(local) for z in self.zones)
        self.set_click_through(not hit)

        confirm_zone = next((z for z in self.zones if z.kind == "confirm_box"), None)
        self.model.hover_confirm(confirm_zone is not None and confirm_zone.rect.contains(local))

    def mousePressEvent(self, event: Any) -> None:
        pos = QPointF(event.position())
        for z in reversed(self.zones):
            if not z.rect.contains(pos):
                continue
            if z.kind == "stop":
                if self.model.on_stop:
                    self.model.on_stop()
                event.accept()
                return
            if z.kind == "confirm_now":
                self.model.answer_confirm(True)
                event.accept()
                return
            if z.kind == "confirm_cancel":
                self.model.answer_confirm(False)
                event.accept()
                return
            if z.kind == "answer_dismiss":
                self.model.dismiss_ink(z.item_id, by_user=True)
                event.accept()
                return
            if z.kind == "answer_copy":
                item = next((x for x in self.model.ink if x.id == z.item_id), None)
                if item and item.text:
                    cb = QGuiApplication.clipboard()
                    if cb:
                        cb.setText(item.text)
                event.accept()
                return
        super().mousePressEvent(event)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        pal = current_palette()
        geo = self.geometry()
        ox, oy = float(geo.x()), float(geo.y())
        now = self.model.time
        self.zones = []

        # 1. Drawings / Ink
        for item in self.model.ink:
            self._paint_ink(p, pal, item, ox, oy, now)

        # 2. Flight comet trail
        for pt, size, alpha in self.model.trail:
            lx, ly = pt.x() - ox, pt.y() - oy
            if -40 <= lx <= geo.width() + 40 and -40 <= ly <= geo.height() + 40:
                c = QColor(pal.canopy)
                c.setAlphaF(alpha)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(c)
                p.drawEllipse(QPointF(lx, ly), size / 2.0, size / 2.0)

        # 3. Click ripple
        if self.model.ripple is not None:
            rpt, rtime = self.model.ripple
            k = max(0.0, (now - rtime) / 0.6)
            if k <= 1.0:
                c = QColor(pal.canopy)
                c.setAlphaF(max(0.0, 0.7 * (1.0 - k)))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(c, 2.0))
                radius = 13.0 * (0.4 + 1.2 * k)
                p.drawEllipse(QPointF(rpt.x() - ox, rpt.y() - oy), radius, radius)

        # 4. Buddy Drop + Rings + Bubble + Pill (only on screen holding Buddy)
        tip = QPointF(self.model.tip.x() - ox, self.model.tip.y() - oy)
        on_screen = -60 <= tip.x() <= geo.width() + 60 and -60 <= tip.y() <= geo.height() + 60
        if self.model.visible and on_screen:
            center = QPointF(tip.x() + BUDDY_TIP_TO_CENTER.x(), tip.y() + BUDDY_TIP_TO_CENTER.y())
            self._paint_buddy(p, pal, tip, now)
            if self.model.bubble is not None:
                self._paint_bubble(p, pal, self.model.bubble, center, geo.width(), now)
            if self.model.confirm is not None:
                self._paint_confirm_pill(p, pal, self.model.confirm, center, geo.width(), now)
            elif self.model.state != BuddyState.IDLE and self.model.label_text:
                self._paint_label_pill(p, pal, center, geo.width(), now)

        p.end()

    def _paint_buddy(self, p: QPainter, pal: Palette, tip: QPointF, now: float) -> None:
        # Box origin so tip is at (3, 3) inside 28x28
        bx = tip.x() - 3.0 + self.model.shake
        by = tip.y() - 3.0 - 1.5 * self.model.breath
        cx = bx + 16.0
        cy = by + 16.0

        # Listening audio rings
        if self.model.state == BuddyState.LISTENING:
            lv = self.model.mic_level
            for scale_base, mult, alpha in ((1.0, 0.9, 0.55), (1.3, 1.3, 0.22)):
                c = QColor(pal.canopy)
                c.setAlphaF(alpha)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(c, 1.4))
                r = 11.0 * (scale_base + lv * mult)
                p.drawEllipse(QPointF(cx, cy), r, r)

        # Done burst ring
        if self.model.burst_start is not None:
            b = now - self.model.burst_start
            if 0.0 <= b < 0.6:
                c = QColor(pal.landed)
                c.setAlphaF(0.5 * (1.0 - b / 0.6))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.setPen(QPen(c, 2.0))
                r = 11.0 * (0.6 + 1.6 * (b / 0.6))
                p.drawEllipse(QPointF(cx, cy), r, r)

        p.save()
        p.translate(cx, cy)
        breath_scale = 1.0 + 0.035 * self.model.breath
        p.scale(self.model.scale * breath_scale, self.model.scale * breath_scale)
        p.rotate(self.model.tilt)
        p.translate(-cx, -cy)

        # Soft glow shadow
        glow_col = QColor(pal.dot_for(self.model.state))
        glow_col.setAlphaF(0.32)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(glow_col)
        p.drawPath(drop_painter_path(BUDDY_SIZE + 5.0, bx - 2.5, by - 1.0))

        # Body gradient
        path = drop_painter_path(BUDDY_SIZE, bx, by)
        c0, c1, c2 = pal.gradient_for(self.model.state)
        grad = QLinearGradient(bx, by, bx + BUDDY_SIZE, by + BUDDY_SIZE)
        grad.setColorAt(0.0, c0)
        grad.setColorAt(0.5, c1)
        grad.setColorAt(1.0, c2)
        p.setBrush(grad)
        p.setPen(QPen(QColor(255, 255, 255, 240), 1.6))
        p.drawPath(path)

        # Thinking shimmer inside clipped Drop
        if self.model.state == BuddyState.THINKING:
            p.save()
            p.setClipPath(path)
            phase = (now % 1.1) / 1.1
            sx = bx - 20.0 + 48.0 * phase
            shim = QLinearGradient(sx, by, sx + 14.0, by + BUDDY_SIZE)
            shim.setColorAt(0.0, QColor(255, 255, 255, 0))
            shim.setColorAt(0.5, QColor(255, 255, 255, 190))
            shim.setColorAt(1.0, QColor(pal.sky.red(), pal.sky.green(), pal.sky.blue(), 0))
            p.fillRect(QRectF(bx, by, BUDDY_SIZE, BUDDY_SIZE), shim)
            p.restore()

        # Specular highlight
        p.save()
        p.translate(bx + 12.5, by + 12.5)
        p.rotate(-45.0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 90))
        p.drawEllipse(QPointF(0.0, 0.0), 4.5, 3.0)
        p.restore()

        # Inner glyph
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255))
        if self.model.state in (BuddyState.PAUSED, BuddyState.WAITING):
            p.drawRoundedRect(QRectF(cx - 3.3, cy - 3.5, 2.2, 7.0), 0.8, 0.8)
            p.drawRoundedRect(QRectF(cx + 1.1, cy - 3.5, 2.2, 7.0), 0.8, 0.8)
        elif self.model.state == BuddyState.ERROR:
            p.setPen(QColor(255, 255, 255))
            p.setFont(QFont("Segoe UI", 9, QFont.Weight.Black))
            p.drawText(QRectF(cx - 6, cy - 7, 12, 14), Qt.AlignmentFlag.AlignCenter, "!")
        elif self.model.state == BuddyState.DONE:
            p.setPen(QPen(QColor(255, 255, 255), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(cx - 3.5, cy), QPointF(cx - 0.8, cy + 2.8))
            p.drawLine(QPointF(cx - 0.8, cy + 2.8), QPointF(cx + 3.8, cy - 2.5))

        p.restore()

    def _paint_bubble(self, p: QPainter, pal: Palette, bubble: Bubble, center: QPointF, width: float, now: float) -> None:
        alpha = bubble.opacity(now)
        if alpha <= 0.01:
            return
        shown = bubble.text[: bubble.visible_chars(now)]
        if not shown:
            return
        p.save()
        p.setOpacity(alpha)
        font = QFont("Segoe UI", 10, QFont.Weight.Medium)
        p.setFont(font)
        fm = QFontMetricsF(font)
        max_w = 240.0
        text_rect = fm.boundingRect(QRectF(0, 0, max_w - 22.0, 200.0), Qt.TextFlag.TextWordWrap, shown)
        bw = max(60.0, text_rect.width() + 22.0)
        bh = max(30.0, text_rect.height() + 14.0)
        flip = center.x() + 24.0 + bw > width - 12.0
        bx = (center.x() - 22.0 - bw) if flip else (center.x() + 22.0)
        by = max(8.0, center.y() - bh / 2.0)
        box = QRectF(bx, by, bw, bh)
        p.setBrush(pal.surface_float)
        p.setPen(QPen(pal.hairline_strong, 1.0))
        p.drawRoundedRect(box, 12.0, 12.0)
        p.setPen(pal.ink)
        p.drawText(box.adjusted(11.0, 7.0, -11.0, -7.0), Qt.TextFlag.TextWordWrap, shown)
        p.restore()

    def _paint_label_pill(self, p: QPainter, pal: Palette, center: QPointF, width: float, now: float) -> None:
        font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        p.setFont(font)
        fm = QFontMetricsF(font)
        txt = self.model.label_text
        tw = fm.horizontalAdvance(txt)
        pw = 10.0 + 6.0 + 7.0 + tw + 7.0 + 18.0 + 4.0
        ph = 26.0
        px = min(max(8.0, center.x() - pw / 2.0), max(8.0, width - pw - 8.0))
        py = center.y() + PILL_GAP
        pill = QRectF(px, py, pw, ph)

        p.setBrush(pal.surface_float)
        p.setPen(QPen(pal.hairline_strong, 1.0))
        p.drawRoundedRect(pill, ph / 2.0, ph / 2.0)

        dot = QColor(pal.dot_for(self.model.state))
        if self.model.state == BuddyState.LISTENING:
            dot.setAlphaF(0.55 + 0.45 * math.cos(2.0 * math.pi * now / 1.2))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(dot)
        p.drawEllipse(QPointF(px + 13.0, py + ph / 2.0), 3.0, 3.0)

        p.setPen(pal.ink)
        p.drawText(QRectF(px + 22.0, py, tw + 4.0, ph), Qt.AlignmentFlag.AlignVCenter, txt)

        stop_rect = QRectF(px + pw - 22.0, py + 4.0, 18.0, 18.0)
        btn_bg = QColor(pal.ink)
        btn_bg.setAlphaF(0.10)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(btn_bg)
        p.drawEllipse(stop_rect)
        p.setBrush(pal.ink)
        p.drawRoundedRect(QRectF(stop_rect.center().x() - 3.5, stop_rect.center().y() - 3.5, 7.0, 7.0), 1.5, 1.5)
        self.zones.append(_InteractiveZone("stop", stop_rect))

    def _paint_confirm_pill(
        self, p: QPainter, pal: Palette, c: ConfirmPrompt, center: QPointF, width: float, now: float
    ) -> None:
        rem = c.remaining(now)
        secs = max(0, math.ceil(rem))
        font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        p.setFont(font)
        fm = QFontMetricsF(font)
        summary = c.summary if len(c.summary) <= 44 else (c.summary[:43] + "…")
        sw = fm.horizontalAdvance(summary)
        time_txt = f"in {secs} s"
        tw = fm.horizontalAdvance(time_txt)
        cancel_w = 54.0
        now_w = 46.0
        ph = 34.0
        pw = 8.0 + 22.0 + 8.0 + sw + 8.0 + tw + 10.0 + cancel_w + 4.0 + now_w + 6.0
        px = min(max(8.0, center.x() - pw / 2.0), max(8.0, width - pw - 8.0))
        py = center.y() + PILL_GAP
        pill = QRectF(px, py, pw, ph)
        self.zones.append(_InteractiveZone("confirm_box", pill))

        p.setBrush(pal.surface_float)
        p.setPen(QPen(pal.hold if c.hover_start is not None else pal.hairline_strong, 1.2))
        p.drawRoundedRect(pill, ph / 2.0, ph / 2.0)

        # Countdown ring
        ring_rect = QRectF(px + 6.0, py + 6.0, 22.0, 22.0)
        track = QColor(pal.hold if c.hover_start is not None else pal.ink)
        track.setAlphaF(0.20)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(track, 2.2))
        p.drawEllipse(ring_rect)
        frac = max(0.0, min(1.0, rem / max(0.1, c.total)))
        p.setPen(QPen(pal.hold, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(ring_rect, 90 * 16, int(-360.0 * frac * 16))
        p.setPen(pal.ink)
        p.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        p.drawText(ring_rect, Qt.AlignmentFlag.AlignCenter, str(secs))

        # Summary + countdown text
        p.setFont(font)
        x_cur = px + 36.0
        p.setPen(pal.ink)
        p.drawText(QRectF(x_cur, py, sw + 4.0, ph), Qt.AlignmentFlag.AlignVCenter, summary)
        x_cur += sw + 8.0
        p.setPen(pal.ink2)
        p.drawText(QRectF(x_cur, py, tw + 4.0, ph), Qt.AlignmentFlag.AlignVCenter, time_txt)
        x_cur += tw + 10.0

        # Cancel button (filled ink pill)
        cancel_rect = QRectF(x_cur, py + 5.0, cancel_w, 24.0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(pal.ink)
        p.drawRoundedRect(cancel_rect, 12.0, 12.0)
        p.setPen(pal.surface)
        p.drawText(cancel_rect, Qt.AlignmentFlag.AlignCenter, "Cancel")
        self.zones.append(_InteractiveZone("confirm_cancel", cancel_rect))

        # Now button (canopy border/text)
        now_rect = QRectF(x_cur + cancel_w + 4.0, py + 5.0, now_w, 24.0)
        p.setBrush(pal.canopy_soft)
        p.setPen(QPen(pal.canopy, 1.0))
        p.drawRoundedRect(now_rect, 12.0, 12.0)
        p.setPen(pal.canopy)
        p.drawText(now_rect, Qt.AlignmentFlag.AlignCenter, "Now")
        self.zones.append(_InteractiveZone("confirm_now", now_rect))

    def _paint_ink(self, p: QPainter, pal: Palette, item: InkItem, ox: float, oy: float, now: float) -> None:
        alpha = item.opacity(now)
        if alpha <= 0.01:
            return
        r = item.rect.translated(-ox, -oy)
        if r.right() < -80 or r.left() > self.width() + 80 or r.bottom() < -80 or r.top() > self.height() + 80:
            return

        p.save()
        p.setOpacity(alpha)
        col = QColor(item.color)
        shape = item.shape

        if shape == "circle":
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(col, item.line_width))
            p.drawEllipse(r)
        elif shape in ("box", "highlight"):
            box = r.adjusted(-3, -3, 3, 3)
            fill = QColor(col)
            fill.setAlphaF(0.14)
            p.setBrush(fill)
            p.setPen(QPen(col, item.line_width))
            p.drawRoundedRect(box, 6.0, 6.0)
        elif shape == "rect":
            p.setBrush(Qt.BrushStyle.NoBrush)
            pen = QPen(col, 2.0, Qt.PenStyle.DashLine)
            p.setPen(pen)
            p.drawRoundedRect(r, 6.0, 6.0)
        elif shape == "ellipse":
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(col, item.line_width))
            p.drawEllipse(r)
        elif shape == "line" and item.end is not None:
            p.setPen(QPen(col, item.line_width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(r.topLeft(), QPointF(item.end.x() - ox, item.end.y() - oy))
        elif shape == "arrow" and item.end is not None:
            self._paint_arrow(p, r.topLeft(), QPointF(item.end.x() - ox, item.end.y() - oy), col, item.line_width)
        elif shape in ("stroke", "pen", "marker") and len(item.points) >= 2:
            prog = 1.0 if shape == "stroke" else min(1.0, max(0.0, (now - item.start) / max(0.1, item.duration)))
            self._paint_polyline(p, item.points, ox, oy, col, item.line_width, prog, marker=(shape == "marker"))
        elif shape == "step":
            badge = QRectF(r.center().x() - 13.0, r.center().y() - 13.0, 26.0, 26.0)
            p.setPen(QPen(QColor(255, 255, 255, 220), 1.5))
            p.setBrush(col)
            p.drawEllipse(badge)
            p.setPen(QColor(255, 255, 255))
            p.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, str(item.step_num or 1))
            if item.text:
                self._paint_ink_label(p, pal, item.text, badge, col)
        elif shape == "label" and item.text:
            self._paint_ink_label(p, pal, item.text, r, col)
        elif shape == "text" and item.text:
            p.setFont(QFont("Segoe UI", 11, QFont.Weight.DemiBold))
            p.setPen(col)
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, item.text)
        elif shape in ("card", "answer") and item.text:
            self._paint_answer_card(p, pal, item, r, col)

        if item.text and shape in ("box", "highlight", "circle", "ellipse", "arrow"):
            self._paint_ink_label(p, pal, item.text, r, col)
        p.restore()

    def _paint_arrow(self, p: QPainter, a: QPointF, b: QPointF, col: QColor, width: float) -> None:
        angle = math.atan2(b.y() - a.y(), b.x() - a.x())
        head = 14.0
        end_line = QPointF(b.x() - math.cos(angle) * head * 0.6, b.y() - math.sin(angle) * head * 0.6)
        p.setPen(QPen(col, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(a, end_line)
        tip = QPainterPath()
        tip.moveTo(b)
        tip.lineTo(b.x() - math.cos(angle - math.pi / 7.0) * head, b.y() - math.sin(angle - math.pi / 7.0) * head)
        tip.lineTo(b.x() - math.cos(angle + math.pi / 7.0) * head, b.y() - math.sin(angle + math.pi / 7.0) * head)
        tip.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawPath(tip)

    def _paint_polyline(
        self,
        p: QPainter,
        points: list[QPointF],
        ox: float,
        oy: float,
        col: QColor,
        width: float,
        progress: float,
        *,
        marker: bool,
    ) -> None:
        if progress <= 0.0:
            return
        c = QColor(col)
        if marker:
            c.setAlphaF(min(c.alphaF(), 0.38))
        path = QPainterPath()
        pts = [QPointF(pt.x() - ox, pt.y() - oy) for pt in points]
        count = max(2, round(len(pts) * progress))
        path.moveTo(pts[0])
        for pt in pts[1:count]:
            path.lineTo(pt)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(c, max(width, 14.0 if marker else width), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawPath(path)

    def _paint_ink_label(self, p: QPainter, _pal: Palette, text: str, near: QRectF, col: QColor) -> None:
        font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        p.setFont(font)
        fm = QFontMetricsF(font)
        bounds = fm.boundingRect(QRectF(0, 0, 260, 60), Qt.TextFlag.TextWordWrap, text)
        w = bounds.width() + 20.0
        h = bounds.height() + 10.0
        x = min(max(8.0, near.center().x() - w / 2.0), max(8.0, self.width() - w - 8.0))
        y = (near.bottom() + 8.0) if (near.bottom() + 10.0 + h < self.height()) else max(8.0, near.top() - 8.0 - h)
        pill = QRectF(x, y, w, h)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawRoundedRect(pill, h / 2.0, h / 2.0)
        p.setPen(QColor(255, 255, 255))
        p.drawText(pill, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, text)

    def _paint_answer_card(self, p: QPainter, pal: Palette, item: InkItem, near: QRectF, col: QColor) -> None:
        font = QFont("Segoe UI", 9.5)
        p.setFont(font)
        fm = QFontMetricsF(font)
        max_w = 340.0
        text = item.text or ""
        t_bounds = fm.boundingRect(QRectF(0, 0, max_w - 28.0, 260.0), Qt.TextFlag.TextWordWrap, text)
        w = max(220.0, t_bounds.width() + 28.0)
        h = t_bounds.height() + 52.0
        x = min(max(12.0, near.x()), max(12.0, self.width() - w - 12.0))
        y = min(max(12.0, near.y()), max(12.0, self.height() - h - 12.0))
        card = QRectF(x, y, w, h)

        p.setBrush(pal.surface_float)
        p.setPen(QPen(col, 1.2))
        p.drawRoundedRect(card, 12.0, 12.0)

        p.setPen(pal.ink)
        p.drawText(QRectF(x + 14.0, y + 12.0, w - 28.0, t_bounds.height() + 4.0), Qt.TextFlag.TextWordWrap, text)

        btn_y = y + h - 30.0
        copy_rect = QRectF(x + 14.0, btn_y, 52.0, 22.0)
        dismiss_rect = QRectF(x + w - 72.0, btn_y, 58.0, 22.0)
        p.setFont(QFont("Segoe UI", 8.5, QFont.Weight.DemiBold))
        p.setBrush(pal.surface_sunken)
        p.setPen(QPen(pal.hairline_strong, 1.0))
        p.drawRoundedRect(copy_rect, 6.0, 6.0)
        p.drawRoundedRect(dismiss_rect, 6.0, 6.0)
        p.setPen(pal.ink)
        p.drawText(copy_rect, Qt.AlignmentFlag.AlignCenter, "Copy")
        p.setPen(pal.ink2)
        p.drawText(dismiss_rect, Qt.AlignmentFlag.AlignCenter, "Dismiss")
        self.zones.append(_InteractiveZone("answer_copy", copy_rect, item.id))
        self.zones.append(_InteractiveZone("answer_dismiss", dismiss_rect, item.id))


class OverlayController:
    """Manages per-screen OverlayWindows and advances BuddyModel at 60 Hz."""

    def __init__(self, model: BuddyModel | None = None) -> None:
        self.model = model or BuddyModel()
        self.windows: list[OverlayWindow] = []
        self._visible_to_capture = False
        self._timer = QTimer()
        self._timer.setInterval(16)  # ~60 Hz
        self._timer.timeout.connect(self._tick)
        self._last_topmost_t: float = 0.0
        self.model.on_wake = self.wake

    def wake(self) -> None:
        if not self.windows:
            return
        for w in self.windows:
            w.ensure_topmost()
        self._last_topmost_t = time.monotonic()
        if self._timer.interval() != 16:
            self._timer.setInterval(16)
        if not self._timer.isActive():
            self._timer.start()
            self._tick()

    def start(self) -> None:
        self.rebuild_screens()
        if self.model.has_active_visuals():
            self._timer.setInterval(self.model.preferred_tick_ms())
            self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        for w in self.windows:
            w.hide()
            w.deleteLater()
        self.windows.clear()

    def rebuild_screens(self) -> None:
        for w in self.windows:
            w.hide()
            w.deleteLater()
        self.windows.clear()
        union = None
        for screen in QGuiApplication.screens():
            avail = screen.availableGeometry()
            union = avail if union is None else union.united(avail)
            win = OverlayWindow(screen, self.model)
            win.set_visible_to_capture(self._visible_to_capture)
            win.show()
            self.windows.append(win)
        self.model.bounds = QRectF(union) if union is not None else None

    def set_visible_to_capture(self, on: bool) -> None:
        self._visible_to_capture = on
        for w in self.windows:
            w.set_visible_to_capture(on)

    def _tick(self) -> None:
        try:
            pos = QCursor.pos()
            ptr = QPointF(float(pos.x()), float(pos.y()))
        except Exception:
            ptr = self.model.tip
        self.model.advance(ptr)
        for w in self.windows:
            w.update_hit_test(ptr)
            w.update()
        now_m = time.monotonic()
        if now_m - self._last_topmost_t >= 1.0 and self.model.has_active_visuals():
            self._last_topmost_t = now_m
            for w in self.windows:
                w.ensure_topmost()
        if not self.model.has_active_visuals():
            self._timer.stop()
            return
        desired = self.model.preferred_tick_ms()
        if self._timer.interval() != desired:
            self._timer.setInterval(desired)


def build_ink_item_from_command(
    cmd: Any,
    mapping: Any,
    *,
    element_rect: tuple[int, int, int, int] | None = None,
    fallback_point: QPointF | None = None,
) -> InkItem | None:
    """Convert a parsed `freefall.commands.Command` draw line + `Mapping` into a screen-space `InkItem`."""
    raw_verb = str(getattr(cmd, "verb", ""))
    shape = raw_verb.removeprefix("el_")
    args = dict(getattr(cmd, "args", {}) or {})
    now = BuddyModel.now()
    keep = bool(args.get("keep", False))
    ttl = math.inf if keep else GUIDE_INK_SECONDS
    color = parse_draw_color(args.get("color"))
    width = float(args.get("width") or 3.0)
    text = args.get("text")
    name = args.get("id")
    step_num = args.get("n") if shape == "step" else None
    straight = bool(args.get("straight", False))

    def to_global(x: float, y: float) -> QPointF:
        if mapping is None:
            return QPointF(x, y)
        gx, gy = mapping.to_global(x, y)
        return QPointF(gx, gy)

    if element_rect is not None:
        ex, ey, ew, eh = element_rect
        p0 = to_global(ex, ey)
        p1 = to_global(ex + ew, ey + eh)
        rect = QRectF(p0, p1).normalized()
        if shape == "arrow":
            start_pt = QPointF(max(8.0, rect.left() - 48.0), max(8.0, rect.top() - 32.0))
            end_pt = QPointF(rect.left() + 4.0, rect.center().y())
            return InkItem(
                id=uuid.uuid4().hex,
                shape="arrow",
                rect=QRectF(start_pt, end_pt),
                end=end_pt,
                color=color,
                until=now + ttl,
                start=now,
                name=name,
                text=text,
                line_width=width,
                straight=straight,
                keep=keep,
            )
    elif shape == "circle" and {"x", "y", "r"} <= args.keys():
        cx, cy, r = float(args["x"]), float(args["y"]), float(args["r"])
        c = to_global(cx, cy)
        p_edge = to_global(cx + r, cy + r)
        rx = max(4.0, abs(p_edge.x() - c.x()))
        ry = max(4.0, abs(p_edge.y() - c.y()))
        rect = QRectF(c.x() - rx, c.y() - ry, 2.0 * rx, 2.0 * ry)
    elif shape in ("box", "highlight", "ellipse", "rect") and {"x", "y", "w", "h"} <= args.keys():
        x, y, w, h = float(args["x"]), float(args["y"]), float(args["w"]), float(args["h"])
        p0 = to_global(x, y)
        p1 = to_global(x + w, y + h)
        rect = QRectF(p0, p1).normalized()
    elif shape in ("line", "arrow") and {"x1", "y1", "x2", "y2"} <= args.keys():
        p0 = to_global(float(args["x1"]), float(args["y1"]))
        p1 = to_global(float(args["x2"]), float(args["y2"]))
        return InkItem(
            id=uuid.uuid4().hex,
            shape=shape,
            rect=QRectF(p0, p1),
            end=p1,
            color=color,
            until=now + ttl,
            start=now,
            name=name,
            text=text,
            line_width=width,
            straight=straight,
            keep=keep,
        )
    elif shape == "stroke" and args.get("pts"):
        pts = [to_global(float(pt[0]), float(pt[1])) for pt in args["pts"]]
        xs = [pt.x() for pt in pts]
        ys = [pt.y() for pt in pts]
        rect = QRectF(min(xs), min(ys), max(1.0, max(xs) - min(xs)), max(1.0, max(ys) - min(ys)))
        return InkItem(
            id=uuid.uuid4().hex,
            shape="stroke",
            rect=rect,
            points=pts,
            color=color,
            until=now + ttl,
            start=now,
            name=name,
            line_width=width,
            keep=keep,
        )
    elif shape in ("pen", "marker") and {"x", "y", "moves"} <= args.keys():
        cx, cy = float(args["x"]), float(args["y"])
        pts = [to_global(cx, cy)]
        for dx, dy in args["moves"]:
            cx += float(dx)
            cy += float(dy)
            pts.append(to_global(cx, cy))
        xs = [pt.x() for pt in pts]
        ys = [pt.y() for pt in pts]
        rect = QRectF(min(xs), min(ys), max(1.0, max(xs) - min(xs)), max(1.0, max(ys) - min(ys)))
        total_dist = sum(math.hypot(b.x() - a.x(), b.y() - a.y()) for a, b in zip(pts, pts[1:]))
        speed = float(args.get("speed") or (900 if shape == "marker" else 700))
        dur = max(0.2, total_dist / max(50.0, speed))
        return InkItem(
            id=uuid.uuid4().hex,
            shape=shape,
            rect=rect,
            points=pts,
            color=color,
            until=now + dur + ttl,
            start=now,
            name=name,
            line_width=width,
            duration=dur,
            keep=keep,
        )
    elif {"x", "y"} <= args.keys():
        pt = to_global(float(args["x"]), float(args["y"]))
        rect = QRectF(pt.x() - 2.0, pt.y() - 2.0, 4.0, 4.0)
    elif shape in ("answer", "card"):
        pt = fallback_point or QPointF(300.0, 200.0)
        rect = QRectF(pt.x(), pt.y(), 280.0, 120.0)
    else:
        return None

    return InkItem(
        id=uuid.uuid4().hex,
        shape=shape,
        rect=rect,
        color=color,
        until=now + ttl,
        start=now,
        name=name,
        text=text,
        step_num=step_num,
        line_width=width,
        straight=straight,
        keep=keep,
    )


def ink_item_from_wire(data: dict[str, Any], mapping: Any) -> InkItem | None:
    """Convert a wire ``ink.draw`` payload into a screen-space ``InkItem``."""
    shape = str(data.get("shape") or "")
    if shape == "clear":
        return None
    params = dict(data.get("params") or {})
    color = parse_draw_color(data.get("color"))
    ttl_s = max(0.2, float(data.get("ttl_ms") or 1200) / 1000.0)
    now = BuddyModel.now()

    def to_global(x: float, y: float) -> QPointF:
        if mapping is None:
            return QPointF(x, y)
        gx, gy = mapping.to_global(x, y)
        return QPointF(gx, gy)

    if shape == "arrow" and {"x1", "y1", "x2", "y2"} <= params.keys():
        p0 = to_global(float(params["x1"]), float(params["y1"]))
        p1 = to_global(float(params["x2"]), float(params["y2"]))
        return InkItem(
            id=uuid.uuid4().hex,
            shape="arrow",
            rect=QRectF(p0, p1),
            end=p1,
            color=color,
            until=now + ttl_s,
            start=now,
            text=params.get("text"),
        )
    if shape == "line" and {"x1", "y1", "x2", "y2"} <= params.keys():
        p0 = to_global(float(params["x1"]), float(params["y1"]))
        p1 = to_global(float(params["x2"]), float(params["y2"]))
        return InkItem(
            id=uuid.uuid4().hex,
            shape="line",
            rect=QRectF(p0, p1),
            end=p1,
            color=color,
            until=now + ttl_s,
            start=now,
        )
    x = float(params.get("x", 0))
    y = float(params.get("y", 0))
    r_val = params.get("r")
    w = float(params.get("w", (float(r_val) * 2.0) if r_val is not None else 40.0))
    h = float(params.get("h", w))
    p0 = to_global(x, y)
    p1 = to_global(x + w, y + h)
    return InkItem(
        id=uuid.uuid4().hex,
        shape=shape,
        rect=QRectF(p0, p1).normalized(),
        color=color,
        until=now + ttl_s,
        start=now,
        text=params.get("text"),
    )
