"""Windows UI Automation (UIA) accessibility adapter for Freefall.

Pure normalization/mapping helpers stay dependency-free so tests can validate
role mapping, password-field redaction, coordinate conversion and Protocol v1
payloads on any OS. Live inspection and element actions load ``uiautomation``
lazily on Windows and fail soft when UIA or COM is unavailable.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

MAX_NODES = 1500
MAX_DEPTH = 24
MAX_ELEMENTS = 150
MAX_TEXT = 200
MAX_CHAIN_VALUE_CHARS = 120

# UIA ControlTypeId -> Freefall canonical AX role names.
# Keeping the AX* prefix ensures `live.resolve` (TEXT_ROLES, BUTTON_ROLES,
# INTERACTIVE) and `commands.element_role` handle Windows elements identically
# to macOS elements.
CONTROL_TYPE_ROLES: dict[int, str] = {
    50000: "AXButton",
    50031: "AXMenuButton",
    50002: "AXCheckBox",
    50013: "AXRadioButton",
    50003: "AXComboBox",
    50004: "AXTextField",
    50030: "AXTextArea",
    50005: "AXLink",
    50019: "AXTab",
    50011: "AXMenuItem",
    50010: "AXMenuBar",
    50007: "AXRow",
    50024: "AXRow",
    50029: "AXCell",
    50015: "AXSlider",
    50016: "AXSlider",
    50020: "AXStaticText",
    50006: "AXImage",
    50032: "AXWindow",
}

VALUE_CONTROL_TYPES = frozenset({50003, 50004, 50030})
ACTIONABLE_ROLES = frozenset(
    {
        "AXButton",
        "AXCheckBox",
        "AXRadioButton",
        "AXMenuItem",
        "AXMenuButton",
        "AXPopUpButton",
        "AXLink",
        "AXDisclosureTriangle",
        "AXTab",
        "AXTextField",
        "AXTextArea",
        "AXSearchField",
        "AXComboBox",
        "AXCell",
        "AXRow",
        "AXSlider",
        "AXIncrementor",
    }
)

# UIA PropertyIds cached in a single cross-process ElementFromHandleBuildCache call.
UIA_BOUNDING_RECTANGLE = 30001
UIA_PROCESS_ID = 30002
UIA_CONTROL_TYPE = 30003
UIA_NAME = 30005
UIA_IS_ENABLED = 30010
UIA_AUTOMATION_ID = 30011
UIA_HELP_TEXT = 30013
UIA_IS_PASSWORD = 30019
UIA_IS_OFFSCREEN = 30022

CACHED_PROPERTIES = (
    UIA_BOUNDING_RECTANGLE,
    UIA_PROCESS_ID,
    UIA_CONTROL_TYPE,
    UIA_NAME,
    UIA_IS_ENABLED,
    UIA_AUTOMATION_ID,
    UIA_HELP_TEXT,
    UIA_IS_PASSWORD,
    UIA_IS_OFFSCREEN,
)

# UIA PatternIds used when reading text values or acting on elements.
PATTERN_INVOKE = 10000
PATTERN_VALUE = 10002
PATTERN_EXPAND_COLLAPSE = 10005
PATTERN_SELECTION_ITEM = 10010
PATTERN_TOGGLE = 10015
PATTERN_LEGACY_IACCESSIBLE = 10018

TREE_SCOPE_SUBTREE = 7

FRAME_HOST_CLASS = "ApplicationFrameWindow"
CORE_WINDOW_CLASS = "Windows.UI.Core.CoreWindow"

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_SYNCHRONIZE = 0x00100000
WAIT_TIMEOUT = 0x00000102


@dataclass
class RawUIAElement:
    """Normalized snapshot of one UI Automation node."""

    control_type: int
    name: str = ""
    automation_id: str = ""
    help_text: str = ""
    value: str | None = None
    is_enabled: bool = True
    is_password: bool = False
    is_offscreen: bool = False
    process_id: int = 0
    # Screen coordinates: (left, top, right, bottom) in physical pixels.
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    children: list[RawUIAElement] = field(default_factory=list)
    hwnd: int = 0


def role_for_control_type(control_type: int) -> str:
    return CONTROL_TYPE_ROLES.get(control_type, "AXGroup")


def reads_value(control_type: int, is_password: bool, under_password: bool) -> bool:
    """Only plain text/combo fields read ValuePattern; never password fields or descendants."""
    return not is_password and not under_password and control_type in VALUE_CONTROL_TYPES


def clean_text(value: Any, limit: int = MAX_TEXT) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return cleaned[:limit] or None


def screen_rect_to_frame(
    rect: tuple[float, float, float, float],
    region: tuple[float, float, float, float],
    frame_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    """Map physical screen ``(left, top, right, bottom)`` into frame ``(x, y, w, h)`` pixels."""
    left, top, right, bottom = rect
    rx, ry, rw, rh = region
    fw, fh = frame_size
    if rw <= 0 or rh <= 0 or fw <= 0 or fh <= 0:
        return (0, 0, 0, 0)
    sx = fw / rw
    sy = fh / rh
    x = round((left - rx) * sx)
    y = round((top - ry) * sy)
    w = round(max(0.0, right - left) * sx)
    h = round(max(0.0, bottom - top) * sy)
    return (x, y, w, h)


def window_rects_to_frame(
    rects: Sequence[tuple[int, int, int, int]],
    region: tuple[float, float, float, float],
    frame_size: tuple[int, int],
) -> list[list[int]]:
    out: list[list[int]] = []
    for r in rects:
        x, y, w, h = screen_rect_to_frame(r, region, frame_size)
        if w > 0 and h > 0:
            out.append([x, y, w, h])
    return out


def _element_fields(node: RawUIAElement, x: int, y: int, w: int, h: int) -> dict[str, Any]:
    role = role_for_control_type(node.control_type)
    el: dict[str, Any] = {"role": role, "x": x, "y": y, "w": w, "h": h}
    title = clean_text(node.name)
    label = clean_text(node.help_text)
    aid = clean_text(node.automation_id)
    value = None if node.is_password else clean_text(node.value)
    if title:
        el["title"] = title
    if label and label != title:
        el["label"] = label
    if aid:
        el["id"] = aid
    if value is not None:
        el["value"] = value
    if not node.is_enabled:
        el["enabled"] = False
    return el


def _has_descriptor(el: dict[str, Any]) -> bool:
    return any(k in el for k in ("title", "label", "id", "value"))


def flatten_elements(
    roots: Sequence[RawUIAElement],
    *,
    region: tuple[float, float, float, float],
    frame_size: tuple[int, int],
    target_pid: int | None = None,
    max_elements: int = MAX_ELEMENTS,
    include_n: bool = True,
) -> tuple[list[dict[str, Any]], bool]:
    """Flatten UIA trees into Protocol v1 ``AXElement`` dicts.

    Enforces privacy & visibility boundaries:
    - password fields and their entire subtrees are dropped;
    - when ``target_pid`` is set, nodes from any other process are dropped;
    - offscreen or zero-size elements and centres outside the frame are dropped;
    - actionable and enabled elements are ordered before passive text.
    """
    fw, fh = frame_size
    candidates: list[tuple[tuple[int, int, int, int, int], dict[str, Any]]] = []
    idx = 0

    def walk(node: RawUIAElement) -> None:
        nonlocal idx
        if node.is_password:
            return
        if target_pid is not None and node.process_id != target_pid:
            return
        if not node.is_offscreen:
            x, y, w, h = screen_rect_to_frame(node.rect, region, frame_size)
            cx, cy = x + w // 2, y + h // 2
            if w > 0 and h > 0 and 0 <= cx < fw and 0 <= cy < fh:
                el = _element_fields(node, x, y, w, h)
                role = el["role"]
                actionable = role in ACTIONABLE_ROLES
                if actionable or (role != "AXGroup" and role != "AXWindow" and _has_descriptor(el)):
                    key = (0 if actionable else 1, 0 if node.is_enabled else 1, round(y / 8), x, idx)
                    candidates.append((key, el))
                    idx += 1
        for child in node.children:
            walk(child)

    for root in roots:
        walk(root)

    candidates.sort(key=lambda item: item[0])
    truncated = len(candidates) > max_elements
    selected = [item[1] for item in candidates[:max_elements]]
    if include_n:
        for pos, el in enumerate(selected, start=1):
            el["n"] = pos
    return selected, truncated


def build_ax_result(
    query_id: str,
    roots: Sequence[RawUIAElement],
    *,
    app: str | None,
    region: tuple[float, float, float, float],
    frame_size: tuple[int, int],
    target_pid: int | None = None,
    windows: Sequence[tuple[int, int, int, int]] | None = None,
) -> dict[str, Any]:
    """Build a Protocol v1 ``ax.result`` payload."""
    elements, _ = flatten_elements(
        roots,
        region=region,
        frame_size=frame_size,
        target_pid=target_pid,
        include_n=False,
    )
    payload: dict[str, Any] = {
        "query_id": query_id,
        "app": app,
        "elements": elements,
        "frame": [int(frame_size[0]), int(frame_size[1])],
    }
    if windows is not None:
        payload["windows"] = window_rects_to_frame(windows, region, frame_size)
    return payload


def build_ax_elements(
    table_id: str,
    frame_seq: int,
    roots: Sequence[RawUIAElement],
    *,
    region: tuple[float, float, float, float],
    frame_size: tuple[int, int],
    target_pid: int | None = None,
    previous_elements: list[dict[str, Any]] | None = None,
    previous_table: str | None = None,
) -> dict[str, Any]:
    """Build a Protocol v1 ``ax.elements`` payload (with ``unchanged`` diffing)."""
    elements, truncated = flatten_elements(
        roots,
        region=region,
        frame_size=frame_size,
        target_pid=target_pid,
        include_n=True,
    )
    frame_dim = [int(frame_size[0]), int(frame_size[1])]
    if previous_table and previous_elements is not None and elements == previous_elements:
        return {
            "table": previous_table,
            "frame_seq": int(frame_seq),
            "frame": frame_dim,
            "unchanged": True,
        }
    payload: dict[str, Any] = {
        "table": table_id,
        "frame_seq": int(frame_seq),
        "frame": frame_dim,
        "elements": elements,
    }
    if truncated:
        payload["truncated"] = True
    return payload


def match_snapshot_element(
    roots: Sequence[RawUIAElement],
    target: dict[str, Any],
    *,
    region: tuple[float, float, float, float],
    frame_size: tuple[int, int],
    target_pid: int | None = None,
    tolerance_px: int = 2,
) -> RawUIAElement | None:
    """Locate the matching non-password ``RawUIAElement`` for a table entry."""
    tx = int(target.get("x", 0))
    ty = int(target.get("y", 0))
    tw = int(target.get("w", 0))
    th = int(target.get("h", 0))
    t_role = target.get("role")
    t_identity = (target.get("title"), target.get("label"), target.get("id"))

    def walk(node: RawUIAElement) -> RawUIAElement | None:
        if node.is_password:
            return None
        if target_pid is not None and node.process_id != target_pid:
            return None
        x, y, w, h = screen_rect_to_frame(node.rect, region, frame_size)
        el = _element_fields(node, x, y, w, h)
        if (
            el["role"] == t_role
            and (el.get("title"), el.get("label"), el.get("id")) == t_identity
            and abs(x - tx) <= tolerance_px
            and abs(y - ty) <= tolerance_px
            and abs(w - tw) <= tolerance_px
            and abs(h - th) <= tolerance_px
        ):
            return node
        for child in node.children:
            found = walk(child)
            if found is not None:
                return found
        return None

    for root in roots:
        found = walk(root)
        if found is not None:
            return found
    return None


# ---------------------------------------------------------------------------
# Live Windows UIA / Win32 runtime
# ---------------------------------------------------------------------------


class _ComScope:
    """Initialize COM/UIA on worker threads when needed, safely no-oping if already set."""

    def __init__(self) -> None:
        self._init = None

    def __enter__(self) -> _ComScope:
        try:
            from uiautomation import uiautomation as auto

            self._init = auto.UIAutomationInitializerInThread()
        except Exception:
            self._init = None
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._init is not None:
            try:
                self._init.Uninitialize()
            except Exception:
                pass
            self._init = None


def _ensure_win32_dpi() -> None:
    from .._win32 import ensure_dpi_aware

    ensure_dpi_aware()


def _pid_of_hwnd(user32: Any, hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def _class_name(user32: Any, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetClassNameW(wintypes.HWND(hwnd), buf, len(buf))
    return buf.value[:n] if n > 0 else ""


def _process_image_name(pid: int) -> str | None:
    if sys.platform != "win32" or pid <= 0:
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, False, pid)
    if not handle:
        return None
    try:
        if kernel32.WaitForSingleObject(handle, 0) != WAIT_TIMEOUT:
            return None
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return Path(buf.value[: size.value]).stem
    finally:
        kernel32.CloseHandle(handle)


def _window_rect(user32: Any, dwmapi: Any, hwnd: int) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if dwmapi is not None:
        res = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if res == 0:
            return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    return (0, 0, 0, 0)


def _is_cloaked(dwmapi: Any, hwnd: int) -> bool:
    if dwmapi is None:
        return False
    cloaked = wintypes.DWORD(0)
    res = dwmapi.DwmGetWindowAttribute(
        wintypes.HWND(hwnd),
        DWMWA_CLOAKED,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return res == 0 and bool(cloaked.value)


def _resolve_owner_hwnd(user32: Any, hwnd: int) -> tuple[int, int]:
    """Return ``(owner_pid, uia_root_hwnd)``, diving into Store CoreWindow children."""
    pid = _pid_of_hwnd(user32, hwnd)
    if _class_name(user32, hwnd) != FRAME_HOST_CLASS:
        return pid, hwnd
    children: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def collect(child: int, _lparam: int) -> int:
        children.append(int(child))
        return 1

    cb = enum_proc(collect)
    user32.EnumChildWindows(wintypes.HWND(hwnd), cb, 0)
    for child in children:
        if _class_name(user32, child) == CORE_WINDOW_CLASS:
            cpid = _pid_of_hwnd(user32, child)
            if cpid:
                return cpid, child
    return pid, hwnd


def list_target_windows(
    *,
    target_pid: int | None = None,
    target_app: str | None = None,
) -> list[tuple[int, int, tuple[int, int, int, int], str | None]]:
    """Return ``[(uia_hwnd, owner_pid, rect, app_name), ...]`` in topmost-first order."""
    if sys.platform != "win32":
        return []
    _ensure_win32_dpi()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    except OSError:
        dwmapi = None

    if target_pid is None and not target_app:
        fg = int(user32.GetForegroundWindow() or 0)
        if not fg or not user32.IsWindowVisible(wintypes.HWND(fg)) or user32.IsIconic(wintypes.HWND(fg)):
            return []
        if _is_cloaked(dwmapi, fg):
            return []
        pid, root_hwnd = _resolve_owner_hwnd(user32, fg)
        return [(root_hwnd, pid, _window_rect(user32, dwmapi, fg), _process_image_name(pid))]

    top_hwnds: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def collect(hwnd: int, _lparam: int) -> int:
        top_hwnds.append(int(hwnd))
        return 1

    cb = enum_proc(collect)
    user32.EnumWindows(cb, 0)
    needle = target_app.strip().lower().removesuffix(".exe") if target_app else None
    out: list[tuple[int, int, tuple[int, int, int, int], str | None]] = []
    pid_names: dict[int, str | None] = {}

    for hwnd in top_hwnds:
        if not user32.IsWindowVisible(wintypes.HWND(hwnd)) or user32.IsIconic(wintypes.HWND(hwnd)):
            continue
        if _is_cloaked(dwmapi, hwnd):
            continue
        ex = user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE)
        if (ex & WS_EX_TOOLWINDOW) and not (ex & WS_EX_APPWINDOW):
            continue
        pid, root_hwnd = _resolve_owner_hwnd(user32, hwnd)
        if pid <= 0:
            continue
        if pid not in pid_names:
            pid_names[pid] = _process_image_name(pid)
        name = pid_names[pid]
        if target_pid is not None and pid != target_pid:
            continue
        if needle is not None and (not name or (needle not in name.lower() and name.lower() not in needle)):
            continue
        out.append((root_hwnd, pid, _window_rect(user32, dwmapi, hwnd), name))
    return out


def _build_cache_request(uia: Any) -> Any:
    cache = uia.CreateCacheRequest()
    for prop_id in CACHED_PROPERTIES:
        cache.AddProperty(prop_id)
    cache.TreeScope = TREE_SCOPE_SUBTREE
    cache.TreeFilter = uia.ControlViewCondition
    return cache


def _read_cached_node(
    auto: Any,
    elem: Any,
    hwnd: int,
    *,
    under_password: bool,
    depth: int,
    counter: list[int],
    max_nodes: int,
    max_depth: int,
) -> RawUIAElement:
    counter[0] += 1
    try:
        control_type = int(elem.CachedControlType or 0)
    except Exception:
        control_type = 0
    try:
        is_password = bool(elem.CachedIsPassword)
    except Exception:
        # Fail closed when a property read fails on a live node.
        is_password = True
    try:
        is_enabled = bool(elem.CachedIsEnabled)
    except Exception:
        is_enabled = False
    try:
        is_offscreen = bool(elem.CachedIsOffscreen)
    except Exception:
        is_offscreen = False
    try:
        pid = int(elem.CachedProcessId or 0)
    except Exception:
        pid = 0
    try:
        r = elem.CachedBoundingRectangle
        rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        rect = (0, 0, 0, 0)
    try:
        name = str(elem.CachedName or "")
    except Exception:
        name = ""
    try:
        aid = str(elem.CachedAutomationId or "")
    except Exception:
        aid = ""
    try:
        help_text = str(elem.CachedHelpText or "")
    except Exception:
        help_text = ""

    value: str | None = None
    if reads_value(control_type, is_password, under_password):
        try:
            vp = auto.Control.CreateControlFromElement(elem).GetPattern(PATTERN_VALUE)
            if vp is not None:
                value = clean_text(vp.Value, MAX_TEXT)
        except Exception:
            value = None

    children: list[RawUIAElement] = []
    if not is_password and not under_password and depth < max_depth and counter[0] < max_nodes:
        try:
            kids = elem.GetCachedChildren()
            if kids is not None:
                for i in range(int(kids.Length)):
                    if counter[0] >= max_nodes:
                        break
                    children.append(
                        _read_cached_node(
                            auto,
                            kids.GetElement(i),
                            hwnd,
                            under_password=False,
                            depth=depth + 1,
                            counter=counter,
                            max_nodes=max_nodes,
                            max_depth=max_depth,
                        )
                    )
        except Exception:
            pass

    return RawUIAElement(
        control_type=control_type,
        name=name,
        automation_id=aid,
        help_text=help_text,
        value=value,
        is_enabled=is_enabled,
        is_password=is_password,
        is_offscreen=is_offscreen,
        process_id=pid,
        rect=rect,
        children=children,
        hwnd=hwnd,
    )


def read_window_tree(
    hwnd: int,
    *,
    max_nodes: int = MAX_NODES,
    max_depth: int = MAX_DEPTH,
) -> RawUIAElement | None:
    """Read a cached UIA subtree for ``hwnd``. Fails soft with ``None``."""
    if sys.platform != "win32" or not hwnd:
        return None
    _ensure_win32_dpi()
    try:
        from uiautomation import uiautomation as auto
    except Exception:
        return None
    with _ComScope():
        try:
            uia = auto._AutomationClient.instance().IUIAutomation
            cache = _build_cache_request(uia)
            root = uia.ElementFromHandleBuildCache(hwnd, cache)
            if root is None:
                return None
            return _read_cached_node(
                auto,
                root,
                hwnd,
                under_password=False,
                depth=0,
                counter=[0],
                max_nodes=max_nodes,
                max_depth=max_depth,
            )
        except Exception:
            return None


def _virtual_screen_region() -> tuple[float, float, float, float]:
    from .windows import SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    return (
        float(user32.GetSystemMetrics(SM_XVIRTUALSCREEN)),
        float(user32.GetSystemMetrics(SM_YVIRTUALSCREEN)),
        float(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)),
        float(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)),
    )


class WindowsUIAAdapter:
    """Stateful Windows UIA adapter producing ``ax.result`` / ``ax.elements`` and acting on elements."""

    def __init__(self) -> None:
        self._table_seq = 0
        self._last_table: str | None = None
        self._last_elements: list[dict[str, Any]] | None = None
        self._last_frame_size: tuple[int, int] | None = None
        self._last_roots: list[RawUIAElement] = []
        self._last_target_pid: int | None = None

    def snapshot(
        self,
        *,
        target_pid: int | None = None,
        target_app: str | None = None,
    ) -> tuple[list[RawUIAElement], list[tuple[int, int, int, int]], str | None, int | None]:
        windows = list_target_windows(target_pid=target_pid, target_app=target_app)
        roots: list[RawUIAElement] = []
        rects: list[tuple[int, int, int, int]] = []
        app_name: str | None = None
        resolved_pid: int | None = target_pid
        for uia_hwnd, pid, rect, name in windows:
            if app_name is None and name:
                app_name = name
            if resolved_pid is None and pid:
                resolved_pid = pid
            rects.append(rect)
            tree = read_window_tree(uia_hwnd)
            if tree is not None:
                roots.append(tree)
        self._last_roots = roots
        self._last_target_pid = resolved_pid if (target_pid is not None or target_app is not None) else None
        return roots, rects, app_name, self._last_target_pid

    def query(
        self,
        query_id: str,
        *,
        target_pid: int | None = None,
        target_app: str | None = None,
        region: tuple[float, float, float, float] | None = None,
        frame_size: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        roots, rects, app_name, scoped_pid = self.snapshot(target_pid=target_pid, target_app=target_app)
        reg = region or _virtual_screen_region()
        fsize = frame_size or (max(1, int(reg[2])), max(1, int(reg[3])))
        return build_ax_result(
            query_id,
            roots,
            app=app_name,
            region=reg,
            frame_size=fsize,
            target_pid=scoped_pid,
            windows=rects,
        )

    def elements_payload(
        self,
        frame_seq: int,
        frame_size: tuple[int, int],
        *,
        target_pid: int | None = None,
        target_app: str | None = None,
        region: tuple[float, float, float, float] | None = None,
    ) -> dict[str, Any]:
        roots, _rects, _app_name, scoped_pid = self.snapshot(target_pid=target_pid, target_app=target_app)
        reg = region or _virtual_screen_region()
        prev_els = self._last_elements if self._last_frame_size == frame_size else None
        prev_tbl = self._last_table if self._last_frame_size == frame_size else None
        next_id = f"t{self._table_seq + 1}"
        payload = build_ax_elements(
            next_id,
            frame_seq,
            roots,
            region=reg,
            frame_size=frame_size,
            target_pid=scoped_pid,
            previous_elements=prev_els,
            previous_table=prev_tbl,
        )
        if payload.get("unchanged") is not True:
            self._table_seq += 1
            self._last_table = payload["table"]
            self._last_elements = payload["elements"]
            self._last_frame_size = frame_size
        return payload

    def act(
        self,
        element: dict[str, Any],
        action: str,
        *,
        text: str = "",
        target_pid: int | None = None,
        target_app: str | None = None,
        region: tuple[float, float, float, float] | None = None,
        frame_size: tuple[int, int] | None = None,
    ) -> tuple[bool, str | None, str]:
        """Re-locate ``element`` on live UIA and perform ``press``, ``focus`` or ``type``."""
        if sys.platform != "win32":
            return False, "bad_command: Windows UIA is only available on Windows", "noop"
        reg = region or _virtual_screen_region()
        fsize = frame_size or self._last_frame_size or (max(1, int(reg[2])), max(1, int(reg[3])))
        roots, _rects, _app, scoped_pid = self.snapshot(target_pid=target_pid, target_app=target_app)
        node = match_snapshot_element(roots, element, region=reg, frame_size=fsize, target_pid=scoped_pid)
        if node is None:
            return False, "stale_target", "noop"
        if node.is_password:
            return False, "bad_command: secure text fields are never acted on by element", "noop"
        if not node.is_enabled:
            return False, "element_disabled", "noop"
        return _perform_uia_action(node, action, text=text, region=reg)


def _find_live_control(auto: Any, node: RawUIAElement, region: tuple[float, float, float, float]) -> Any:
    """Re-acquire a live ``uiautomation.Control`` in the current COM thread for ``node``."""
    left, top, right, bottom = node.rect
    cx, cy = (left + right) // 2, (top + bottom) // 2
    ctrl = auto.ControlFromPoint(cx, cy)
    cur = ctrl
    while cur is not None:
        try:
            r = cur.BoundingRectangle
            if (
                int(cur.ControlType or 0) == node.control_type
                and int(cur.ProcessId or 0) == node.process_id
                and abs(r.left - left) <= 2
                and abs(r.top - top) <= 2
                and abs(r.right - right) <= 2
                and abs(r.bottom - bottom) <= 2
            ):
                return cur
            cur = cur.GetParentControl()
        except Exception:
            break
    # Fallback: walk root hwnd with ControlFromHandle if covered or hit-test missed.
    if node.hwnd:
        root = auto.ControlFromHandle(node.hwnd)
        if root is not None:
            stack = [root]
            visited = 0
            while stack and visited < MAX_NODES:
                item = stack.pop()
                visited += 1
                try:
                    if item.IsPassword:
                        continue
                    r = item.BoundingRectangle
                    if (
                        int(item.ControlType or 0) == node.control_type
                        and int(item.ProcessId or 0) == node.process_id
                        and abs(r.left - left) <= 2
                        and abs(r.top - top) <= 2
                        and abs(r.right - right) <= 2
                        and abs(r.bottom - bottom) <= 2
                        and str(item.Name or "") == node.name
                    ):
                        return item
                    for child in reversed(item.GetChildren() or []):
                        stack.append(child)
                except Exception:
                    continue
    return None


def _try_press_patterns(ctrl: Any) -> bool:
    """Invoke the first supported UIA press/activate pattern on ``ctrl``."""
    for pattern_id, method in (
        (PATTERN_INVOKE, lambda p: p.Invoke(waitTime=0)),
        (PATTERN_TOGGLE, lambda p: p.Toggle(waitTime=0)),
        (PATTERN_SELECTION_ITEM, lambda p: p.Select(waitTime=0)),
        (PATTERN_EXPAND_COLLAPSE, lambda p: p.Expand(waitTime=0)),
        (PATTERN_LEGACY_IACCESSIBLE, lambda p: p.DoDefaultAction(waitTime=0)),
    ):
        try:
            pat = ctrl.GetPattern(pattern_id)
            if pat is not None and method(pat):
                return True
        except Exception:
            continue
    return False


def _perform_uia_action(
    node: RawUIAElement,
    action: str,
    *,
    text: str = "",
    region: tuple[float, float, float, float],
) -> tuple[bool, str | None, str]:
    try:
        from uiautomation import uiautomation as auto
    except Exception:
        return False, "bad_command: uiautomation package unavailable", "noop"
    with _ComScope():
        ctrl = _find_live_control(auto, node, region)
        if ctrl is None:
            return False, "stale_target", "noop"
        try:
            if ctrl.IsPassword:
                return False, "bad_command: secure text fields are never acted on by element", "noop"
            if not ctrl.IsEnabled:
                return False, "element_disabled", "noop"
        except Exception:
            return False, "stale_target", "noop"

        if action == "focus":
            try:
                ok = bool(ctrl.SetFocus())
                return (ok, None if ok else "stale_target", "ax-focus")
            except Exception:
                return False, "stale_target", "noop"

        if action == "press":
            if _try_press_patterns(ctrl):
                return True, None, "ax-press"
            return False, "bad_command: element supports no press pattern", "noop"

        if action == "type":
            if node.control_type not in VALUE_CONTROL_TYPES:
                return False, "bad_command: element is not a text field", "noop"
            try:
                vp = ctrl.GetPattern(PATTERN_VALUE)
                if vp is None:
                    return False, "bad_command: field has no ValuePattern", "noop"
                if vp.IsReadOnly:
                    return False, "bad_command: the field is read-only", "noop"
                current = str(vp.Value or "")
                ok = bool(vp.SetValue(current + text, waitTime=0))
                return (ok, None if ok else "stale_target", "ax-value")
            except Exception:
                return False, "stale_target", "noop"

        return False, f"bad_command: unknown element action {action!r}", "noop"


def element_chain(gx: float, gy: float, depth: int = 4) -> list[Any]:
    """Return the Windows UIA element at ``(gx, gy)`` plus up to ``depth`` ancestors."""
    from .ax import AXElement

    if sys.platform != "win32":
        return []
    _ensure_win32_dpi()
    try:
        from uiautomation import uiautomation as auto
    except Exception:
        return []

    with _ComScope():
        try:
            cur = auto.ControlFromPoint(int(round(gx)), int(round(gy)))
        except Exception:
            return []
        chain: list[AXElement] = []
        steps = 0
        while cur is not None and steps <= depth:
            try:
                try:
                    if bool(cur.IsPassword):
                        return []
                except Exception:
                    return []
                ctype = int(cur.ControlType or 0)
                role = role_for_control_type(ctype)
                name = clean_text(cur.Name, MAX_CHAIN_VALUE_CHARS) or ""
                desc = clean_text(cur.HelpText, MAX_CHAIN_VALUE_CHARS) or ""
                val = ""
                if reads_value(ctype, False, False):
                    try:
                        vp = cur.GetPattern(PATTERN_VALUE)
                        if vp is not None:
                            val = clean_text(vp.Value, MAX_CHAIN_VALUE_CHARS) or ""
                    except Exception:
                        val = ""
                r = cur.BoundingRectangle
                chain.append(
                    AXElement(
                        role=role,
                        title=name,
                        description=desc,
                        value=val,
                        x=float(r.left),
                        y=float(r.top),
                        w=float(max(0, r.right - r.left)),
                        h=float(max(0, r.bottom - r.top)),
                        ref=None,
                    )
                )
                if role == "AXWindow":
                    break
                cur = cur.GetParentControl()
                steps += 1
            except Exception:
                break
        return chain


def press(element: Any) -> bool:
    """Press a Windows ``AXElement`` by re-locating its center via UIA."""
    if sys.platform != "win32" or getattr(element, "w", 0) <= 0 or getattr(element, "h", 0) <= 0:
        return False
    _ensure_win32_dpi()
    try:
        from uiautomation import uiautomation as auto
    except Exception:
        return False
    cx = int(round(element.x + element.w / 2))
    cy = int(round(element.y + element.h / 2))
    with _ComScope():
        try:
            ctrl = auto.ControlFromPoint(cx, cy)
            if ctrl is None:
                return False
            try:
                if bool(ctrl.IsPassword):
                    return False
            except Exception:
                return False
            return _try_press_patterns(ctrl)
        except Exception:
            return False
    return False


def is_trusted() -> bool:
    """True on Windows when ``uiautomation`` COM can initialize."""
    if sys.platform != "win32":
        return False
    try:
        from uiautomation import uiautomation as auto

        with _ComScope():
            return auto._AutomationClient.instance().IUIAutomation is not None
    except Exception:
        return False
