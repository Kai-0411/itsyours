"""Freefall design tokens, Buddy states, Drop geometry, and Bezier flight physics."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPainterPath


class BuddyState(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    WORKING = "working"
    WAITING = "waiting"
    PAUSED = "paused"
    ERROR = "error"
    DONE = "done"

    @classmethod
    def from_label(cls, label: str) -> BuddyState:
        mapping = {
            "Listening": cls.LISTENING,
            "Thinking": cls.THINKING,
            "Working": cls.WORKING,
            "Paused": cls.PAUSED,
            "Waiting for you": cls.WAITING,
            "Error": cls.ERROR,
            "Done": cls.DONE,
        }
        return mapping.get(label, cls.IDLE)

    @property
    def word(self) -> str:
        words = {
            BuddyState.IDLE: "",
            BuddyState.LISTENING: "Listening",
            BuddyState.THINKING: "Thinking",
            BuddyState.WORKING: "Working",
            BuddyState.WAITING: "Waiting for you",
            BuddyState.PAUSED: "Paused",
            BuddyState.ERROR: "Error",
            BuddyState.DONE: "Done",
        }
        return words[self]

    @property
    def uses_canopy(self) -> bool:
        return self not in (BuddyState.WAITING, BuddyState.PAUSED, BuddyState.ERROR)


@dataclass(frozen=True)
class Palette:
    is_dark: bool
    canopy: QColor
    canopy_hi: QColor
    canopy_deep: QColor
    canopy_soft: QColor
    sky: QColor
    hold: QColor
    hold_deep: QColor
    cutaway: QColor
    landed: QColor
    ink: QColor
    ink2: QColor
    ink3: QColor
    hairline: QColor
    hairline_strong: QColor
    surface: QColor
    surface_sunken: QColor
    surface_float: QColor
    stratos: QColor

    def dot_for(self, state: BuddyState) -> QColor:
        if state in (BuddyState.WAITING, BuddyState.PAUSED):
            return self.hold
        if state == BuddyState.ERROR:
            return self.cutaway
        if state == BuddyState.DONE:
            return self.landed
        return self.canopy

    def gradient_for(self, state: BuddyState) -> tuple[QColor, QColor, QColor]:
        if state in (BuddyState.WAITING, BuddyState.PAUSED):
            c0 = QColor(self.hold)
            c0.setAlphaF(0.88)
            return c0, self.hold, self.hold_deep
        if state == BuddyState.ERROR:
            c0 = QColor(self.cutaway)
            c0.setAlphaF(0.88)
            return c0, self.cutaway, self.cutaway
        return self.canopy_hi, self.canopy, self.canopy_deep


def _rgba(hex_rgb: int, alpha: float = 1.0) -> QColor:
    c = QColor((hex_rgb >> 16) & 0xFF, (hex_rgb >> 8) & 0xFF, hex_rgb & 0xFF)
    c.setAlphaF(alpha)
    return c


LIGHT_PALETTE = Palette(
    is_dark=False,
    canopy=_rgba(0xFF6233),
    canopy_hi=_rgba(0xFF8F61),
    canopy_deep=_rgba(0xE34A1C),
    canopy_soft=_rgba(0xFF6233, 0.12),
    sky=_rgba(0x5E9BFF),
    hold=_rgba(0xF2A600),
    hold_deep=_rgba(0xD48A00),
    cutaway=_rgba(0xE3365A),
    landed=_rgba(0x1FA971),
    ink=_rgba(0x15171C),
    ink2=_rgba(0x5A606C),
    ink3=_rgba(0x8C919C),
    hairline=_rgba(0x15171C, 0.10),
    hairline_strong=_rgba(0x15171C, 0.18),
    surface=_rgba(0xFFFFFF),
    surface_sunken=_rgba(0xF2F3F5),
    surface_float=_rgba(0xFFFFFF, 0.92),
    stratos=_rgba(0x0E1222),
)

DARK_PALETTE = Palette(
    is_dark=True,
    canopy=_rgba(0xFF7246),
    canopy_hi=_rgba(0xFF9C73),
    canopy_deep=_rgba(0xF0582B),
    canopy_soft=_rgba(0xFF7246, 0.16),
    sky=_rgba(0x7EAFFF),
    hold=_rgba(0xFFBB2E),
    hold_deep=_rgba(0xE8A010),
    cutaway=_rgba(0xFF5577),
    landed=_rgba(0x38C98B),
    ink=_rgba(0xF3F4F7),
    ink2=_rgba(0xA4A9B5),
    ink3=_rgba(0x6D7380),
    hairline=_rgba(0xFFFFFF, 0.10),
    hairline_strong=_rgba(0xFFFFFF, 0.18),
    surface=_rgba(0x1D1F26),
    surface_sunken=_rgba(0x15171C),
    surface_float=_rgba(0x1E2028, 0.92),
    stratos=_rgba(0x0E1222),
)


def current_palette() -> Palette:
    """Detect OS light/dark theme via Qt styleHints, defaulting safely to dark."""
    app = QGuiApplication.instance()
    if app is not None:
        try:
            scheme = app.styleHints().colorScheme()
            if scheme == Qt.ColorScheme.Light:
                return LIGHT_PALETTE
            if scheme == Qt.ColorScheme.Dark:
                return DARK_PALETTE
        except Exception:
            pass
    return DARK_PALETTE


# Drop companion geometry constants (matching Theme.swift)
BUDDY_SIZE = 28.0
BUDDY_TIP = QPointF(3.0, 3.0)
BUDDY_TIP_TO_CENTER = QPointF(13.0, 13.0)
BUDDY_REST_OFFSET = QPointF(24.0, 20.0)
BREATH_PERIOD_S = 3.6
TRAIL_SAMPLES = 12
TRAIL_STEP_S = 0.022
MAX_TILT_DEG = 40.0
PILL_GAP = 22.0

SPEED_FACTORS = {"slow": 0.65, "normal": 1.0, "fast": 1.6}


def drop_painter_path(size: float = BUDDY_SIZE, ox: float = 0.0, oy: float = 0.0) -> QPainterPath:
    """The Drop: circle (r=9, center (16,16) in 28pt box) with tangent tip at (3,3)."""
    k = size / 28.0
    cx = ox + 16.0 * k
    cy = oy + 16.0 * k
    r = 9.0 * k
    # Qt draw/arcTo uses counter-clockwise degrees from +X axis (Y down -> invert atan2)
    a0_rad = math.atan2(7.34 - 16.0, 18.43 - 16.0)
    a1_rad = math.atan2(18.43 - 16.0, 7.34 - 16.0)
    a0_deg = -math.degrees(a0_rad)
    a1_deg = -math.degrees(a1_rad)
    sweep_deg = a1_deg - a0_deg
    if sweep_deg > 0:
        sweep_deg -= 360.0

    path = QPainterPath()
    path.moveTo(ox + 3.0 * k, oy + 3.0 * k)
    path.lineTo(ox + 18.43 * k, oy + 7.34 * k)
    path.arcTo(cx - r, cy - r, 2.0 * r, 2.0 * r, a0_deg, sweep_deg)
    path.closeSubpath()
    return path


DRAW_NAMED_COLORS: dict[str, str] = {
    "red": "#E3365A",
    "orange": "#FF6233",
    "yellow": "#F2A600",
    "green": "#1FA971",
    "mint": "#2FD4A3",
    "teal": "#1FA6B8",
    "cyan": "#32ADE6",
    "blue": "#4285FF",
    "indigo": "#5856D6",
    "purple": "#9E5CE6",
    "pink": "#FF4F87",
    "brown": "#A2845E",
    "gray": "#8C919C",
    "white": "#F3F4F7",
    "black": "#15171C",
}


def parse_draw_color(value: str | None, fallback: QColor | None = None) -> QColor:
    """Parse Freefall draw color name or #RRGGBB[AA] into QColor."""
    base = QColor(fallback or DARK_PALETTE.canopy)
    if not value:
        return base
    v = value.strip().lower()
    if v in DRAW_NAMED_COLORS:
        return QColor(DRAW_NAMED_COLORS[v])
    if v.startswith("#") and len(v) in (7, 9):
        try:
            r = int(v[1:3], 16)
            g = int(v[3:5], 16)
            b = int(v[5:7], 16)
            a = int(v[7:9], 16) if len(v) == 9 else 255
            return QColor(r, g, b, a)
        except ValueError:
            return base
    return base


@dataclass(frozen=True)
class Flight:
    """Quadratic Bezier flight arc over the target."""

    start: QPointF
    control: QPointF
    end: QPointF
    duration: float
    start_time: float

    @classmethod
    def plan(cls, start: QPointF, target: QPointF, now: float, speed_name: str = "normal") -> Flight:
        dx = target.x() - start.x()
        dy = target.y() - start.y()
        d = max(0.001, math.hypot(dx, dy))
        mid = QPointF((start.x() + target.x()) / 2.0, (start.y() + target.y()) / 2.0)
        nx, ny = -dy / d, dx / d
        if ny > 0 or (ny == 0 and nx > 0):
            nx, ny = -nx, -ny
        lift = min(d * 0.22, 110.0)
        ctrl = QPointF(mid.x() + nx * lift, mid.y() + ny * lift)
        factor = SPEED_FACTORS.get(speed_name, 1.0)
        duration = min(max(d / 900.0, 0.55), 1.2) / factor
        return cls(start=start, control=ctrl, end=target, duration=duration, start_time=now)

    @staticmethod
    def ease_in_out_cubic(u: float) -> float:
        return 4.0 * u * u * u if u < 0.5 else 1.0 - ((-2.0 * u + 2.0) ** 3) / 2.0

    def progress(self, now: float) -> float:
        return min(max((now - self.start_time) / max(0.001, self.duration), 0.0), 1.0)

    def finished(self, now: float) -> bool:
        return now >= self.start_time + self.duration

    def point(self, e: float) -> QPointF:
        a = (1.0 - e) * (1.0 - e)
        b = 2.0 * (1.0 - e) * e
        c = e * e
        return QPointF(
            a * self.start.x() + b * self.control.x() + c * self.end.x(),
            a * self.start.y() + b * self.control.y() + c * self.end.y(),
        )

    def tangent(self, e: float) -> QPointF:
        return QPointF(
            2.0 * (1.0 - e) * (self.control.x() - self.start.x()) + 2.0 * e * (self.end.x() - self.control.x()),
            2.0 * (1.0 - e) * (self.control.y() - self.start.y()) + 2.0 * e * (self.end.y() - self.control.y()),
        )

    def pose(self, now: float) -> tuple[QPointF, float, float]:
        u = self.progress(now)
        e = self.ease_in_out_cubic(u)
        tan = self.tangent(e)
        angle = math.degrees(math.atan2(tan.y(), tan.x())) + 135.0
        while angle > 180.0:
            angle -= 360.0
        while angle < -180.0:
            angle += 360.0
        w = math.sin(math.pi * u)
        tilt = max(-MAX_TILT_DEG, min(MAX_TILT_DEG, angle * w))
        return self.point(e), tilt, 1.0 + 0.12 * w

    def trail(self, now: float) -> list[tuple[QPointF, float, float]]:
        if self.finished(now):
            return []
        dots: list[tuple[QPointF, float, float]] = []
        for i in range(1, TRAIL_SAMPLES + 1):
            t = now - i * TRAIL_STEP_S
            if t <= self.start_time:
                break
            k = (i - 1) / (TRAIL_SAMPLES - 1)
            pt = self.point(self.ease_in_out_cubic(self.progress(t)))
            dots.append((pt, 7.0 - 6.0 * k, 0.45 * (1.0 - k)))
        return dots
