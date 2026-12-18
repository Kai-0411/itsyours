"""Protocol v1 WebSocket client: screen capture, audio streaming, SendInput, UIA, and hooks."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import math
import os
import queue
import secrets
import shutil
import struct
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
from typing import Any

import mss
import websockets
from PIL import Image, ImageDraw
from PySide6.QtCore import QObject, QPointF, QRectF, Signal
from PySide6.QtGui import QGuiApplication, QImage

from freefall.act.ax_win import WindowsUIAAdapter, list_target_windows
from freefall.act.events import HeldState, plan_events, release_all
from freefall.act.interrupt import UserInputMonitor
from freefall.act.mapping import Mapping
from freefall.act.windows import WindowsBackend
from freefall.capture.displays import display_at, pick_display
from freefall.capture.displays_win import cursor_position, list_displays
from freefall.capture.gate import ChangeGate, downscale, encode_jpeg
from freefall.commands import (
    ELEMENT_REF_VERBS,
    GUIDE_VERBS,
    MUTATING,
    Command,
    Rejected,
    parse_line,
)
from freefall.elements import ElementTable, parse_table
from freefall.safety.killswitch import KillSwitch
from freefall.server import OWNER_APP_ROLE, owner_proof
from freefall.types import DisplayGeometry

from .overlay import OverlayController, build_ink_item_from_command
from .settings_store import AppSettings
from .theme import BuddyState, parse_draw_color

HEADER = struct.Struct(">BdI")

VK_SHORTCUT_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "option": 0x12,
    "win": 0x5B,
    "cmd": 0x5B,
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
}
for _ch in "abcdefghijklmnopqrstuvwxyz0123456789":
    VK_SHORTCUT_MAP[_ch] = ord(_ch.upper())
for _fn in range(1, 13):
    VK_SHORTCUT_MAP[f"f{_fn}"] = 0x6F + _fn


def parse_hotkey_vks(shortcut: str) -> list[int]:
    """Parse a shortcut string like ``Ctrl+Shift+Space`` into Win32 VK codes."""
    vks: list[int] = []
    for raw in (shortcut or "").replace(" ", "").split("+"):
        part = raw.strip().lower()
        if not part:
            continue
        vk = VK_SHORTCUT_MAP.get(part)
        if vk is not None and vk not in vks:
            vks.append(vk)
    return vks


def hotkey_is_down(vks: list[int]) -> bool:
    """True when all VK codes in ``vks`` are currently pressed on Windows."""
    if sys.platform != "win32" or not vks:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    return all((user32.GetAsyncKeyState(vk) & 0x8000) != 0 for vk in vks)


def _foreground_app_info() -> tuple[int, str | None]:
    if sys.platform != "win32":
        return 0, None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    hwnd = int(user32.GetForegroundWindow() or 0)
    if not hwnd:
        return 0, None
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    from freefall.act.ax_win import _process_image_name

    return int(pid.value), _process_image_name(int(pid.value))


def _focus_existing_window(target: str, candidate_exe: str = "") -> bool:
    """Restore and focus an already-open Windows app/window matching `target`."""
    if sys.platform != "win32":
        return False
    low = (target or "").strip().lower()
    exe_stem = Path(candidate_exe).stem.lower() if candidate_exe else ""
    if not low and not exe_stem:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        try:
            dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        except Exception:
            dwmapi = None
        matches: list[int] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _is_cloaked(hwnd: int) -> bool:
            if dwmapi is None:
                return False
            cloaked = wintypes.DWORD(0)
            res = dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            return res == 0 and cloaked.value != 0

        def _proc_stem(hwnd: int) -> str:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return ""
            hproc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not hproc:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(260)
                sz = wintypes.DWORD(260)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(sz)):
                    return Path(buf.value[: sz.value]).stem.lower()
            finally:
                kernel32.CloseHandle(hproc)
            return ""

        def _cb(hwnd: int, _lp: int) -> bool:
            if not user32.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
                return True
            rect = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                if (rect.right - rect.left) <= 1 or (rect.bottom - rect.top) <= 1:
                    return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            tbuf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, tbuf, length + 1)
            title = tbuf.value.strip().lower()
            if not title or title == "itsyours":
                return True
            stem = _proc_stem(hwnd)
            title_match = bool(
                low and (title == low or title.startswith(low + " ") or title.endswith(" - " + low))
            )
            if (exe_stem and stem == exe_stem) or (low and stem == low) or title_match:
                matches.append(hwnd)
                return False
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        if not matches:
            return False
        hwnd = matches[0]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        else:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
        fg = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        cur_tid = kernel32.GetCurrentThreadId()
        attached = bool(fg_tid and fg_tid != cur_tid and user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return True
    except Exception:
        return False


def _safe_open_windows_target(name: str) -> tuple[bool, str | None]:
    """Open a named user folder or desktop application safely without shell execution."""
    target = (name or "").strip()
    if not target or any(ch in target for ch in ("&", "|", ";", ">", "<", "`", "\n", "\r")):
        return False, f"open_not_found: {target}"
    home = Path.home()
    known_folders = {
        "desktop": home / "Desktop",
        "downloads": home / "Downloads",
        "documents": home / "Documents",
        "pictures": home / "Pictures",
        "music": home / "Music",
        "videos": home / "Videos",
        "home": home,
    }
    low = target.lower()
    if low in known_folders and known_folders[low].exists():
        os.startfile(str(known_folders[low]))  # noqa: S606
        return True, None
    aliases = {
        "notepad": "notepad.exe",
        "calculator": "calc.exe",
        "calc": "calc.exe",
        "paint": "mspaint.exe",
        "explorer": "explorer.exe",
        "file explorer": "explorer.exe",
        "files": "explorer.exe",
        "cmd": "cmd.exe",
        "command prompt": "cmd.exe",
        "powershell": "powershell.exe",
        "terminal": "wt.exe",
        "windows terminal": "wt.exe",
        "edge": "msedge.exe",
        "microsoft edge": "msedge.exe",
        "chrome": "chrome.exe",
        "google chrome": "chrome.exe",
        "firefox": "firefox.exe",
        "excel": "excel.exe",
        "microsoft excel": "excel.exe",
        "word": "winword.exe",
        "microsoft word": "winword.exe",
        "powerpoint": "powerpnt.exe",
        "code": "Code.exe",
        "vs code": "Code.exe",
        "vscode": "Code.exe",
        "settings": "ms-settings:",
    }
    candidate = aliases.get(low, target)
    if _focus_existing_window(target, candidate):
        return True, None
    if candidate == "ms-settings:":
        os.startfile(candidate)  # noqa: S606
        return True, None
    exe = shutil.which(candidate) or (shutil.which(candidate + ".exe") if not candidate.lower().endswith(".exe") else None)
    if exe:
        os.startfile(exe)  # noqa: S606
        return True, None
    # Check common Windows program folders for exact .exe stem match
    for root in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local"))) / "Programs",
    ):
        if not root.exists():
            continue
        stem = low.removesuffix(".exe")
        for hit in root.glob(f"**/{stem}.exe"):
            if hit.is_file():
                os.startfile(str(hit))  # noqa: S606
                return True, None
    return False, f"open_not_found: {target}"


class SessionSignals(QObject):
    """Thread-safe Qt signals delivered to the GUI main thread."""

    connected = Signal(dict)
    disconnected = Signal(str)
    label_updated = Signal(str, str)
    task_updated = Signal(dict)
    clock_report = Signal(dict)
    say_received = Signal(str)
    answer_received = Signal(str)
    error_received = Signal(str, str)
    confirm_requested = Signal(str, str, float)
    ink_draw_received = Signal(dict)
    command_done = Signal(dict)
    live_state_changed = Signal(dict)
    live_transcript_received = Signal(dict)
    live_activity_received = Signal(dict)
    mic_level_changed = Signal(float)
    ptt_state_changed = Signal(bool)
    log_message = Signal(str)


class AudioPlayer:
    """Buffered 24 kHz mono PCM16 audio output using sounddevice."""

    def __init__(self, sample_rate: int = 24_000) -> None:
        self.sample_rate = sample_rate
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stream: Any = None

    def _ensure_stream(self) -> None:
        if self._stream is not None:
            return
        try:
            import sounddevice as sd

            def callback(outdata, frames, _time_info, _status) -> None:
                need = frames * 2
                with self._lock:
                    avail = min(need, len(self._buf))
                    chunk = bytes(self._buf[:avail])
                    del self._buf[:avail]
                if len(chunk) < need:
                    chunk += b"\x00" * (need - len(chunk))
                outdata[:] = chunk

            self._stream = sd.RawOutputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=960,
                callback=callback,
            )
            self._stream.start()
        except Exception:
            self._stream = None

    def play(self, pcm16: bytes) -> None:
        if not pcm16:
            return
        self._ensure_stream()
        with self._lock:
            self._buf.extend(pcm16)

    def flush(self) -> None:
        with self._lock:
            self._buf.clear()

    def close(self) -> None:
        self.flush()
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass


class ClientSession:
    """Manages one Protocol v1 WebSocket connection, capture, audio, UIA, and input."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        overlay: OverlayController | None = None,
        signals: SessionSignals | None = None,
        capture_enabled: bool = True,
        install_input_hook: bool = True,
        owner_token: str | None = None,
    ) -> None:
        self.settings = settings
        self.overlay = overlay
        self.signals = signals or SessionSignals()
        self.capture_enabled = capture_enabled
        self.install_input_hook = install_input_hook
        self.owner_token = owner_token

        self.session_id: str | None = None
        self.connected = False
        self.stopped = False
        self.busy = False
        self.live_on = False
        self._t0 = time.monotonic()

        self.killswitch = KillSwitch()
        self.held = HeldState()
        self._win_backend: WindowsBackend | None = None
        self._input_monitor: UserInputMonitor | None = None
        self._uia_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="itsyours-uia")
        self._uia_adapter = WindowsUIAAdapter()
        self._tables: dict[str, ElementTable] = {}
        self._frames: dict[int, Mapping] = {}
        self._latest_mapping: Mapping | None = None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ws: Any = None
        self._send_q: asyncio.Queue[str | bytes] | None = None
        self._stop_event = threading.Event()
        self._cmd_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._in_flight: dict[str, Any] | None = None
        self._generation = uuid.uuid4().hex

        self._mic_stream: Any = None
        self._mic_active = False
        self._audio_seq = 0
        self._frame_seq = 0
        self._gate = ChangeGate(threshold=1.5, heartbeat_s=2.0)
        self._player = AudioPlayer(24_000)
        self._last_client_state: dict[str, Any] | None = None
        self._insert_pending = False
        self._move_samples: list[tuple[float, float, float]] = []

    def clock_now(self) -> float:
        return round(time.monotonic() - self._t0, 6)

    @property
    def effective_mode(self) -> str:
        return self.settings.effective_mode()

    @property
    def is_private(self) -> bool:
        return self.settings.capture_mode == "app" and bool(self.settings.private_app.strip())

    def _capabilities(self) -> list[str]:
        caps = ["ax.query", "ax.elements", "live", "voice.out"]
        if self.overlay is not None and self.settings.drawing_on:
            caps.append("draw")
            if self.settings.drawings_visible and not self.is_private:
                caps.append("draw.visible")
        return caps

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.stopped = False
        if self.install_input_hook and sys.platform == "win32":
            self._start_input_hook()
        self._thread = threading.Thread(target=self._run_loop, name="itsyours-ws", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop_event.set()
        self.stopped = True
        self.stop_listening(send_end=False)
        self._release_all()
        self._player.close()
        if self._input_monitor is not None:
            try:
                self._input_monitor.stop()
            except Exception:
                pass
            self._input_monitor = None
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._close_ws_soon)
        if self._thread is not None and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)
        self._uia_pool.shutdown(wait=False)

    def _close_ws_soon(self) -> None:
        if self._ws is not None:
            asyncio.create_task(self._ws.close())

    def _should_interrupt_on_user_input(self, kind: str, now: float | None = None) -> bool:
        """Apply Freefall InputArbiter rules so micro mouse-jitter or non-Drive modes never falsely pause."""
        if self.effective_mode != "drive":
            return False
        if not (self.busy or self.held.keys or self.held.button):
            self._move_samples.clear()
            return False
        if kind != "mouse_move":
            return True
        tol = (self.settings.pointer_tolerance or "standard").strip().lower()
        threshold = 2 if tol == "strict" else 3
        window = 0.5 if tol == "relaxed" else 0.25
        min_travel = 48.0 if tol == "relaxed" else 0.0
        t = time.monotonic() if now is None else now
        try:
            px, py = cursor_position()
        except Exception:
            px, py = 0.0, 0.0
        self._move_samples = [s for s in self._move_samples if t - s[0] <= window]
        self._move_samples.append((t, px, py))
        if len(self._move_samples) < threshold:
            return False
        if min_travel > 0.0:
            ax, ay = self._move_samples[0][1], self._move_samples[0][2]
            if math.hypot(px - ax, py - ay) < min_travel:
                return False
        return True

    def _start_input_hook(self) -> None:
        def on_user_input(kind: str) -> None:
            if self._should_interrupt_on_user_input(kind):
                self._halt(nack_scope="user-input")

        def on_kill() -> None:
            self._halt(nack_scope="escape")
            self.stopped = True
            if self.live_on:
                self.set_live(False)
            if self.overlay is not None:
                self.overlay.model.set_state(BuddyState.PAUSED, text="Stopped")

        def on_hook_handle(kind: str, keycode: int | None, tagged: bool, now: float | None = None) -> None:
            if not tagged and kind == "key_down" and self.overlay is not None:
                if self.overlay.model.confirm is not None:
                    if keycode == 0x0D:  # Enter -> approve ConfirmPill ("Now")
                        self.overlay.model.answer_confirm(True)
                        return
                    if keycode == 0x1B:  # Esc -> cancel ConfirmPill ("Cancel")
                        self.overlay.model.answer_confirm(False)
                # Clear drawings on single Esc if not a double-Esc kill
                if keycode == 0x1B and self.overlay.model.ink:
                    self.overlay.model.clear_ink(by_user=True)
            orig_handle(kind, keycode, tagged, now)

        mon = UserInputMonitor(self.killswitch, on_user_input=on_user_input, on_kill=on_kill)
        orig_handle = mon.handle
        mon.handle = on_hook_handle  # type: ignore[method-assign]
        mon.start()
        self._input_monitor = mon
        if mon.error:
            self.signals.log_message.emit(f"Input hook warning: {mon.error}")

    # ------------------------------------------------------------------ Outgoing helpers

    def _enqueue(self, payload: str | bytes) -> None:
        if self._loop is not None and self._send_q is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._send_q.put_nowait, payload)

    def send_event(self, kind: str, data: dict[str, Any]) -> None:
        env = {
            "type": kind,
            "id": f"evt_{uuid.uuid4().hex[:16]}",
            "session": self.session_id,
            "ts": self.clock_now(),
            "data": data,
        }
        self._enqueue(json.dumps(env, allow_nan=False))

    def send_media(self, kind: int, seq: int, payload: bytes) -> None:
        if not payload:
            return
        self._enqueue(HEADER.pack(kind, self.clock_now(), seq) + payload)

    def resume_input(self) -> None:
        self.stopped = False
        self._move_samples.clear()
        self._gate = ChangeGate(threshold=1.5, heartbeat_s=1.0)
        self.killswitch = KillSwitch()
        if self._input_monitor is not None:
            self._input_monitor.killswitch = self.killswitch

    def send_text(self, text: str, *, replay: bool = False) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self.resume_input()
        data: dict[str, Any] = {"text": cleaned}
        if replay:
            data["replay"] = True
        self.send_event("input.text.append", data)

    def insert_answer(self, text: str) -> None:
        cleaned = " ".join((text or "").split())[:2000]
        if not cleaned:
            return
        self.resume_input()
        self._insert_pending = True
        self.send_event("answer.insert", {"text": cleaned})

    def set_memory(self, text: str) -> None:
        self.send_event("memory.set", {"text": (text or "")[:2000]})

    def send_confirm_reply(self, confirm_id: str, approved: bool) -> None:
        self.send_event("confirm.reply", {"confirm_id": confirm_id, "approved": bool(approved)})

    def send_draw_event(self, kind: str, ids: list[str] | None = None, by: str = "user") -> None:
        if self.stopped:
            return
        data: dict[str, Any] = {"kind": kind, "by": by}
        if ids:
            data["ids"] = ids[:32]
        self.send_event("draw.event", data)

    def set_live(self, on: bool) -> None:
        if on:
            self.resume_input()
            self.send_event("live.start", {"provider": self.settings.live_provider})
            self.start_listening(for_live=True)
        else:
            self.stop_listening(send_end=False)
            self._player.flush()
            self.send_event("live.stop", {})

    def user_stop(self) -> None:
        self.stopped = True
        self._halt(nack_scope="escape")
        if self.live_on:
            self.set_live(False)

    def start_listening(self, *, for_live: bool = False) -> None:
        if self._mic_active:
            return
        self.resume_input()
        try:
            import sounddevice as sd
        except Exception as exc:
            self.signals.error_received.emit("audio", f"Microphone unavailable: {exc}")
            return

        dev_index = None
        if self.settings.microphone_name:
            try:
                for idx, dev in enumerate(sd.query_devices()):
                    if dev.get("max_input_channels", 0) > 0 and dev.get("name") == self.settings.microphone_name:
                        dev_index = idx
                        break
            except Exception:
                dev_index = None

        def audio_cb(indata, _frames, _time_info, _status) -> None:
            if not self._mic_active:
                return
            pcm = bytes(indata)
            if pcm:
                self._audio_seq += 1
                self.send_media(2, self._audio_seq, pcm)
                # Compute normalized RMS level for Buddy listening rings
                n_samples = len(pcm) // 2
                if n_samples > 0:
                    samples = struct.unpack(f"<{n_samples}h", pcm)
                    rms = math.sqrt(sum(s * s for s in samples) / n_samples) / 32768.0
                    level = min(1.0, rms * 6.0)
                    self.signals.mic_level_changed.emit(level)

        try:
            stream = sd.RawInputStream(
                samplerate=24_000,
                channels=1,
                dtype="int16",
                blocksize=960,
                device=dev_index,
                callback=audio_cb,
            )
            stream.start()
            self._mic_stream = stream
            self._mic_active = True
            self.signals.ptt_state_changed.emit(True)
            if not for_live and self.overlay is not None:
                from .theme import BuddyState

                self.overlay.model.set_state(BuddyState.LISTENING, text="Listening")
        except Exception as exc:
            self.signals.error_received.emit("audio", f"Could not open microphone: {exc}")

    def stop_listening(self, *, send_end: bool = True) -> None:
        was_active = self._mic_active
        self._mic_active = False
        stream, self._mic_stream = self._mic_stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        if was_active:
            self.signals.mic_level_changed.emit(0.0)
            self.signals.ptt_state_changed.emit(False)
            if send_end and self.connected:
                try:
                    px, py = cursor_position()
                except Exception:
                    px, py = 0.0, 0.0
                self.send_event("input.audio.end", {"pointer": {"x": round(px), "y": round(py)}})

    # ------------------------------------------------------------------ Async WS & Capture loops

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._ws_main())
        finally:
            loop.close()
            self._loop = None

    async def _ws_main(self) -> None:
        try:
            async with websockets.connect(self.settings.brain_url, max_size=32 << 20) as ws:
                self._ws = ws
                self._send_q = asyncio.Queue()
                await self._send_session_create()
                tasks = [
                    asyncio.create_task(self._sender_loop(ws)),
                    asyncio.create_task(self._receiver_loop(ws)),
                    asyncio.create_task(self._state_loop()),
                    asyncio.create_task(self._command_worker()),
                ]
                if self.capture_enabled:
                    tasks.append(asyncio.create_task(self._capture_loop()))
                try:
                    await asyncio.gather(*tasks)
                except asyncio.CancelledError:
                    pass
                finally:
                    for t in tasks:
                        t.cancel()
        except Exception as exc:
            if not self._stop_event.is_set():
                self.signals.disconnected.emit(str(exc))
        finally:
            self.connected = False
            self._ws = None
            self._send_q = None
            if self._stop_event.is_set():
                self.signals.disconnected.emit("Disconnected")

    async def _send_session_create(self) -> None:
        try:
            displays = list_displays()
        except Exception:
            displays = [DisplayGeometry(1, 0.0, 0.0, 1920.0, 1080.0, 1.0, True)]
        mode = self.effective_mode
        data: dict[str, Any] = {
            "client": "freefall-windows/0.1.0",
            "platform": "windows",
            "displays": [
                {
                    "id": int(d.display_id),
                    "width_pt": float(d.width_pt),
                    "height_pt": float(d.height_pt),
                    "scale": float(d.scale),
                    "origin": [float(d.x), float(d.y)],
                }
                for d in displays
            ],
            "modes": ["dry-run", "background", "drive", "guide"],
            "mode": mode,
            "input_backend": "sendinput" if mode == "drive" else ("uia" if mode == "background" else mode),
            "capabilities": self._capabilities(),
            "drive_consent": bool(self.settings.drive_consent),
            "capture": "app" if self.is_private else "screen",
            "confirmations": bool(self.settings.confirm_risky),
        }
        if self.is_private:
            data["target_app"] = self.settings.private_app.strip()
        if self.owner_token:
            nonce = secrets.token_hex(32)
            data["owner_nonce"] = nonce
            data["owner_proof"] = owner_proof(self.owner_token, OWNER_APP_ROLE, nonce)
        self.send_event("session.create", data)

    async def _sender_loop(self, ws: Any) -> None:
        assert self._send_q is not None
        while not self._stop_event.is_set():
            item = await self._send_q.get()
            await ws.send(item)

    async def _receiver_loop(self, ws: Any) -> None:
        async for raw in ws:
            if self._stop_event.is_set():
                break
            if isinstance(raw, (bytes, bytearray)):
                if len(raw) >= HEADER.size:
                    kind, _ts, _seq = HEADER.unpack_from(raw)
                    if kind == 3 and not self.stopped:
                        self._player.play(bytes(raw[HEADER.size :]))
                continue
            try:
                env = json.loads(raw)
            except json.JSONDecodeError:
                continue
            await self._handle_server_event(env)

    async def _handle_server_event(self, env: dict[str, Any]) -> None:
        kind = env.get("type")
        d = env.get("data") or {}
        if kind == "session.created":
            self.session_id = d.get("session")
            self.connected = True
            if self.settings.memory_enabled and self.settings.memory_text.strip():
                self.set_memory(self.settings.memory_text)
            self.signals.connected.emit(d)
        elif kind == "computer.label.updated":
            lbl = str(d.get("label") or "")
            detail = str(d.get("detail") or "")
            if lbl in ("Paused", "Listening"):
                self._halt(nack_scope=None)
            self.signals.label_updated.emit(lbl, detail)
        elif kind == "computer.commands":
            frame_seq = d.get("frame_seq")
            for c in d.get("cmds", []):
                item = dict(c)
                if item.get("frame_seq") is None and frame_seq is not None:
                    item["frame_seq"] = frame_seq
                self._cmd_queue.put(item)
        elif kind == "confirm.request":
            req_id = str(d.get("confirm_id") or "")
            summary = str(d.get("summary") or "")
            asked = float(d.get("countdown_s") or 10.0)
            limit = float(self.settings.countdown or 10)
            wait_s = min(asked if asked > 0 else limit, limit)
            self.signals.confirm_requested.emit(req_id, summary, wait_s)
        elif kind == "ink.draw":
            self.signals.ink_draw_received.emit(d)
        elif kind == "say":
            self.signals.say_received.emit(str(d.get("text") or ""))
        elif kind == "task.updated":
            self.signals.task_updated.emit(d)
        elif kind == "clock.report":
            self.signals.clock_report.emit(d)
        elif kind == "live.state":
            self.live_on = bool(d.get("on"))
            if not self.live_on:
                self._player.flush()
                self.stop_listening(send_end=False)
            self.signals.live_state_changed.emit(d)
        elif kind == "live.transcript":
            self.signals.live_transcript_received.emit(d)
        elif kind == "live.activity":
            if d.get("interrupted"):
                self._player.flush()
            self.signals.live_activity_received.emit(d)
        elif kind == "ax.query":
            await self._answer_ax_query(d)
        elif kind == "error":
            code = str(d.get("code") or "error")
            msg = str(d.get("message") or "")
            if code in ("insert", "bad_event"):
                self._insert_pending = False
            self.signals.error_received.emit(code, msg)

    async def _answer_ax_query(self, q: dict[str, Any]) -> None:
        query_id = str(q.get("query_id") or "")
        target_app = self.settings.private_app.strip() if self.is_private else None
        mapping = self._latest_mapping
        region = (
            (mapping.origin_x, mapping.origin_y, mapping.width_pt, mapping.height_pt)
            if mapping is not None
            else None
        )
        fsize = (mapping.shot_w, mapping.shot_h) if mapping is not None else None
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            self._uia_pool,
            lambda: self._uia_adapter.query(query_id, target_app=target_app, region=region, frame_size=fsize),
        )
        self.send_event("ax.result", result)

    async def _capture_loop(self) -> None:
        loop = asyncio.get_running_loop()
        with mss.MSS() as sct:
            while not self._stop_event.is_set():
                t_start = time.monotonic()
                if self.connected and not self.stopped:
                    try:
                        await self._capture_one(sct, loop)
                    except Exception as exc:
                        self.signals.log_message.emit(f"Capture error: {exc}")
                elapsed = time.monotonic() - t_start
                await asyncio.sleep(max(0.05, 0.25 - elapsed))  # ~4 fps max

    async def _capture_one(self, sct: mss.mss, loop: asyncio.AbstractEventLoop) -> None:
        if self.is_private:
            target = self.settings.private_app.strip()
            wins = await loop.run_in_executor(self._uia_pool, lambda: list_target_windows(target_app=target))
            if not wins:
                return  # Private mode fails closed: no window, no frame
            rects = [w[2] for w in wins]
            left = min(r[0] for r in rects)
            top = min(r[1] for r in rects)
            right = max(r[2] for r in rects)
            bottom = max(r[3] for r in rects)
            if right - left <= 1 or bottom - top <= 1:
                return
            grab_box = {"left": left, "top": top, "width": right - left, "height": bottom - top}
            shot = sct.grab(grab_box)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            # Mask everything outside target windows on black so foreign windows never leak
            mask = Image.new("L", img.size, 0)
            draw_mask = ImageDraw.Draw(mask)
            for rl, rt, rr, rb in rects:
                draw_mask.rectangle([rl - left, rt - top, rr - left, rb - top], fill=255)
            black = Image.new("RGB", img.size, (0, 0, 0))
            img = Image.composite(img, black, mask)
            disp = display_at(left + (right - left) / 2.0, top + (bottom - top) / 2.0) or pick_display(0)
            region = (float(left), float(top), float(right - left), float(bottom - top))
            win_count = len(rects)
        else:
            disp = pick_display(0)
            grab_box = {
                "left": int(disp.x),
                "top": int(disp.y),
                "width": int(disp.width_pt),
                "height": int(disp.height_pt),
            }
            shot = sct.grab(grab_box)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
            region = (disp.x, disp.y, disp.width_pt, disp.height_pt)
            win_count = None

        img = downscale(img, 1280)
        keep, changed, _score = self._gate.check(img, self.clock_now())
        if not keep:
            return
        jpeg = encode_jpeg(img, 85)
        fw, fh = img.width, img.height
        self._frame_seq += 1
        seq = self._frame_seq
        mapping = Mapping(fw, fh, region[0], region[1], region[2], region[3], disp.display_id)
        self._frames[seq] = mapping
        if len(self._frames) > 64:
            del self._frames[min(self._frames)]
        self._latest_mapping = mapping

        self.send_media(1, seq, jpeg)
        meta: dict[str, Any] = {
            "seq": seq,
            "width": fw,
            "height": fh,
            "display": int(disp.display_id),
            "scale": float(disp.scale),
            "changed_rect": [0, 0, fw, fh] if changed else [],
            "region": [float(v) for v in region],
        }
        if win_count is not None:
            meta["windows"] = win_count
        self.send_event("media.frame.meta", meta)

        if self.is_private:
            target = self.settings.private_app.strip()
            payload = await loop.run_in_executor(
                self._uia_pool,
                lambda: self._uia_adapter.elements_payload(seq, (fw, fh), target_app=target, region=region),
            )
            if payload.get("unchanged") is not True:
                try:
                    self._tables[payload["table"]] = parse_table(payload)
                    if len(self._tables) > 16:
                        del self._tables[next(iter(self._tables))]
                except ValueError:
                    pass
            self.send_event("ax.elements", payload)

    async def _state_loop(self) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(0.5)
            if not self.connected or self.busy:
                continue
            try:
                px, py = cursor_position()
            except Exception:
                px, py = 0.0, 0.0
            _pid, front_name = _foreground_app_info()
            if self.is_private:
                target = self.settings.private_app.strip().lower().removesuffix(".exe")
                if not front_name or (target not in front_name.lower() and front_name.lower() not in target):
                    front_name = None
            coarse = {
                "held": list(self.held.keys) + (["mouse"] if self.held.button else []),
                "frontmost_app": front_name,
                "pointer": {"x": round(px / 50.0) * 50.0, "y": round(py / 50.0) * 50.0},
                "drive_consent": bool(self.settings.drive_consent),
            }
            if coarse != self._last_client_state:
                self._last_client_state = coarse
                payload = dict(coarse)
                payload["pointer"] = {"x": round(px), "y": round(py)}
                self.send_event("client.state", payload)

    # ------------------------------------------------------------------ Command Execution

    async def _command_worker(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stop_event.is_set():
            try:
                item = self._cmd_queue.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.015)
                continue
            self._in_flight = item
            self.busy = True
            ticket = self._generation
            try:
                result = await self._execute_wire_command(item, ticket, loop)
            except Exception as exc:
                result = {
                    "cmd_id": item.get("cmd_id", ""),
                    "ok": False,
                    "at": self.clock_now(),
                    "error": f"bad_command: {exc}",
                }
            if self._generation == ticket and self._in_flight and self._in_flight.get("cmd_id") == item.get("cmd_id"):
                self._in_flight = None
                self.busy = not self._cmd_queue.empty()
                self.send_event("computer.command.results", {"results": [result]})
                self.signals.command_done.emit({"cmd": item, "result": result})

    async def _execute_wire_command(
        self,
        item: dict[str, Any],
        ticket: str,
        loop: asyncio.AbstractEventLoop,
    ) -> dict[str, Any]:
        cmd_id = str(item.get("cmd_id") or "")
        line = str(item.get("line") or "")
        mode = str(item.get("mode") or self.effective_mode)
        mapping = self._frames.get(item.get("frame_seq") or -1) or self._latest_mapping
        el_ref = item.get("element")
        table = self._tables.get(el_ref["table"]) if isinstance(el_ref, dict) and el_ref.get("table") in self._tables else None

        parsed = parse_line(
            line,
            width=mapping.shot_w if mapping else None,
            height=mapping.shot_h if mapping else None,
            elements=table,
        )
        if parsed is None or isinstance(parsed, Rejected):
            reason = parsed.reason if isinstance(parsed, Rejected) else "unparsed"
            return {"cmd_id": cmd_id, "ok": False, "at": self.clock_now(), "error": f"bad_command: {reason}"}
        cmd: Command = parsed

        # 1. Wait
        if cmd.verb == "wait":
            await asyncio.sleep(float(cmd.args.get("ms", 0)) / 1000.0)
            if self._generation != ticket:
                return {"cmd_id": cmd_id, "ok": False, "at": self.clock_now(), "error": "interrupted"}
            return {"cmd_id": cmd_id, "ok": True, "at": self.clock_now(), "observed": {"via": "noop"}}

        # 2. Non-acting metadata / say / answer / draw / point / clear
        if cmd.verb in ("say", "note", "task", "done"):
            return {"cmd_id": cmd_id, "ok": True, "at": self.clock_now(), "observed": {"via": "noop"}}

        if cmd.verb in ("answer", "el_answer"):
            text = str(cmd.args.get("text") or "")
            self.signals.answer_received.emit(text)
            if self.overlay is not None and self.settings.drawing_on:
                self._show_draw(cmd, mapping, el_ref)
            return {"cmd_id": cmd_id, "ok": True, "at": self.clock_now(), "observed": {"via": "overlay"}}

        if cmd.verb in ("clear", "erase", "point_at", "el_point") or cmd.verb in GUIDE_VERBS:
            ok, err = self._show_draw(cmd, mapping, el_ref)
            res: dict[str, Any] = {"cmd_id": cmd_id, "ok": ok, "at": self.clock_now()}
            if err:
                res["error"] = err
            else:
                res["observed"] = {"via": "overlay"}
            return res

        # Guide mode never executes anything outside GUIDE_VERBS
        if mode == "guide":
            return {
                "cmd_id": cmd_id,
                "ok": False,
                "at": self.clock_now(),
                "error": "guide_mode: Guide mode never acts",
            }

        # 3. Dry-run plans without posting OS input
        if mode == "dry-run":
            planned: list[str] = []
            if cmd.verb in ("move", "click", "double", "drag", "scroll", "type", "press", "hold", "release"):
                evs = plan_events(cmd, mapping, self.held)
                planned = [ev.describe() for ev in evs][:12]
            else:
                planned = [cmd.raw]
            return {
                "cmd_id": cmd_id,
                "ok": True,
                "at": self.clock_now(),
                "observed": {"via": "dry-run", "planned": planned},
            }

        # 4. Copy cropped screenshot image to clipboard
        if cmd.verb == "copy":
            img_info = item.get("image") or {}
            b64 = img_info.get("png")
            if not b64:
                return {"cmd_id": cmd_id, "ok": False, "at": self.clock_now(), "error": "bad_command: missing image"}
            raw_png = base64.b64decode(b64)
            qimg = QImage.fromData(raw_png, "PNG")
            cb = QGuiApplication.clipboard()
            if cb and not qimg.isNull():
                cb.setImage(qimg)
            return {"cmd_id": cmd_id, "ok": True, "at": self.clock_now(), "observed": {"via": "overlay"}}

        # 5. Element commands via UIA (Background & Drive)
        if cmd.verb in ELEMENT_REF_VERBS:
            if not isinstance(el_ref, dict) or table is None or (el := table.get(int(el_ref["n"]))) is None:
                return {"cmd_id": cmd_id, "ok": False, "at": self.clock_now(), "error": "stale_target"}
            action = {"el_press": "press", "el_focus": "focus", "el_type": "type"}.get(cmd.verb, "press")
            text_arg = str(cmd.args.get("text") or "")
            if self.overlay is not None and mapping is not None:
                gx, gy = mapping.to_global(el["x"] + el["w"] / 2.0, el["y"] + el["h"] / 2.0)
                self.overlay.model.fly(QPointF(gx, gy))
            target_app = self.settings.private_app.strip() if self.is_private else None
            region = (mapping.origin_x, mapping.origin_y, mapping.width_pt, mapping.height_pt) if mapping else None
            fsize = (mapping.shot_w, mapping.shot_h) if mapping else None
            ok, err, via = await loop.run_in_executor(
                self._uia_pool,
                lambda: self._uia_adapter.act(
                    el,
                    action,
                    text=text_arg,
                    target_app=target_app,
                    region=region,
                    frame_size=fsize,
                ),
            )
            res = {"cmd_id": cmd_id, "ok": ok, "at": self.clock_now(), "observed": {"via": via}}
            if not ok and err:
                res["error"] = err
            return res

        # 6. Background mode refuses raw pointer/keyboard SendInput (requires Drive)
        if mode == "background":
            return {
                "cmd_id": cmd_id,
                "ok": False,
                "at": self.clock_now(),
                "error": "mode_unavailable: raw input needs Drive mode",
            }

        # 7. Drive mode (requires explicit drive_consent)
        if mode != "drive" or not self.settings.drive_consent:
            return {"cmd_id": cmd_id, "ok": False, "at": self.clock_now(), "error": "mode_unavailable"}

        if cmd.verb == "open":
            if self.is_private:
                return {"cmd_id": cmd_id, "ok": False, "at": self.clock_now(), "error": "off_target_app"}
            ok, err = _safe_open_windows_target(str(cmd.args.get("text") or ""))
            res = {"cmd_id": cmd_id, "ok": ok, "at": self.clock_now(), "observed": {"via": "hid-events"}}
            if not ok and err:
                res["error"] = err
            return res

        # Real SendInput via WindowsBackend
        if self._win_backend is None:
            self._win_backend = WindowsBackend()
        if self.overlay is not None and mapping is not None and "x" in cmd.args and "y" in cmd.args:
            gx, gy = mapping.to_global(float(cmd.args["x"]), float(cmd.args["y"]))
            self.overlay.model.fly(QPointF(gx, gy))
            if cmd.verb in ("click", "double"):
                self.overlay.model.click_ripple(QPointF(gx, gy))

        events = plan_events(cmd, mapping, self.held)
        for ev in events:
            if self._generation != ticket or self.killswitch.stopped:
                self._release_all()
                return {"cmd_id": cmd_id, "ok": False, "at": self.clock_now(), "error": "interrupted"}
            if ev.kind == "sleep":
                await asyncio.sleep(ev.ms / 1000.0)
                continue
            if ev.kind == "scroll":
                await asyncio.sleep(0.02)
            self._win_backend.post(ev)
            if ev.kind == "key_down" and ev.key and ev.key not in self.held.keys:
                self.held.keys.append(ev.key)
            elif ev.kind == "key_up" and ev.key and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
            elif ev.kind == "mouse_down":
                self.held.button = ev.button
            elif ev.kind == "mouse_up":
                self.held.button = None

        return {"cmd_id": cmd_id, "ok": True, "at": self.clock_now(), "observed": {"via": "hid-events"}}

    def _show_draw(self, cmd: Command, mapping: Any, el_ref: Any) -> tuple[bool, str | None]:
        if self.overlay is None:
            return True, None
        m = self.overlay.model
        if cmd.verb == "clear":
            m.clear_ink(by_user=False)
            return True, None
        if cmd.verb == "erase":
            if "id" in cmd.args:
                m.erase_named(str(cmd.args["id"]))
            elif mapping is not None and {"x", "y", "w", "h"} <= cmd.args.keys():
                gx0, gy0 = mapping.to_global(cmd.args["x"], cmd.args["y"])
                gx1, gy1 = mapping.to_global(cmd.args["x"] + cmd.args["w"], cmd.args["y"] + cmd.args["h"])
                m.erase_rect(QRectF(QPointF(gx0, gy0), QPointF(gx1, gy1)).normalized())
            return True, None
        if cmd.verb in ("point_at", "el_point"):
            el_rect_g: QRectF | None = None
            if cmd.verb == "el_point" and "element" in cmd.args:
                el = cmd.args["element"]
                if mapping is None:
                    return False, "no_frame_mapping"
                gx, gy = mapping.to_global(el["x"] + el["w"] / 2.0, el["y"] + el["h"] / 2.0)
                p0 = mapping.to_global(el["x"], el["y"])
                p1 = mapping.to_global(el["x"] + el["w"], el["y"] + el["h"])
                el_rect_g = QRectF(QPointF(p0[0], p0[1]), QPointF(p1[0], p1[1])).normalized()
            elif mapping is not None and {"x", "y"} <= cmd.args.keys():
                gx, gy = mapping.to_global(cmd.args["x"], cmd.args["y"])
            else:
                return False, "no_frame_mapping"
            m.point_to(QPointF(gx, gy))
            if el_rect_g is not None and el_rect_g.width() > 2 and el_rect_g.height() > 2:
                from .overlay import GUIDE_INK_SECONDS, InkItem

                m.add_ink(
                    InkItem(
                        id=uuid.uuid4().hex,
                        shape="box",
                        rect=el_rect_g.adjusted(-4, -4, 4, 4),
                        color=parse_draw_color(None),
                        until=m.now() + GUIDE_INK_SECONDS,
                        start=m.now(),
                    )
                )
            label = cmd.args.get("label")
            if label:
                from .overlay import GUIDE_INK_SECONDS, InkItem

                ly = max(gy + 34.0, el_rect_g.bottom() + 8.0) if el_rect_g is not None else (gy + 34.0)
                m.add_ink(
                    InkItem(
                        id=uuid.uuid4().hex,
                        shape="label",
                        rect=QRectF(gx - 2.0, ly - 2.0, 4.0, 4.0),
                        color=parse_draw_color(None),
                        until=m.now() + GUIDE_INK_SECONDS,
                        start=m.now(),
                        text=str(label),
                    )
                )
            return True, None

        el_rect = None
        if cmd.verb.startswith("el_") and "element" in cmd.args:
            el = cmd.args["element"]
            el_rect = (int(el["x"]), int(el["y"]), int(el["w"]), int(el["h"]))
        item = build_ink_item_from_command(cmd, mapping, element_rect=el_rect, fallback_point=m.tip)
        if item is None:
            return False, "no_frame_mapping"
        ok, err = m.add_ink(item)
        if ok and item.shape in ("pen", "marker") and item.points:
            m.trace(item.points, item.duration)
        return ok, err

    def _release_all(self) -> list[str]:
        released_names: list[str] = []
        if not self.held.keys and not self.held.button:
            return released_names
        evs = release_all(self.held)
        for ev in evs:
            if ev.kind == "key_up" and ev.key:
                released_names.append(ev.key)
            elif ev.kind == "mouse_up":
                released_names.append("mouse")
            if self._win_backend is not None:
                try:
                    self._win_backend.post(ev)
                except Exception:
                    pass
        return released_names

    def _halt(self, nack_scope: str | None) -> None:
        self._generation = uuid.uuid4().hex
        cmd_ids: list[str] = []
        if self._in_flight and self._in_flight.get("cmd_id"):
            cmd_ids.append(str(self._in_flight["cmd_id"]))
        self._in_flight = None
        while not self._cmd_queue.empty():
            try:
                queued = self._cmd_queue.get_nowait()
                if queued.get("cmd_id"):
                    cmd_ids.append(str(queued["cmd_id"]))
            except queue.Empty:
                break
        self.busy = False
        self._insert_pending = False
        self._move_samples.clear()
        released = self._release_all()
        if nack_scope == "escape":
            self._player.flush()
            if self.overlay is not None:
                self.overlay.model.clear_ink(by_user=True)
        if nack_scope is not None and self.connected and (cmd_ids or nack_scope == "escape" or released):
            self.send_event(
                "computer.input.nack",
                {"scope": nack_scope, "cmd_ids": cmd_ids, "released": released},
            )
