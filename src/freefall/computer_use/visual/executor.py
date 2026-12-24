"""Coordinate click executor for the visual fallback (Win32 mouse input).

Only used after the Gateway has checked visual authorization, the write gate,
the write-ahead journal, presentation and the final dispatch fence. Before
clicking it re-validates that the target window still exists, has not moved
or resized since capture, and that the screen point belongs to the expected
process (so a covering window is never clicked by accident).
"""
from __future__ import annotations

import ctypes
import sys
import time
from typing import Any

from .coords import Bounds, point_in_bounds


class _KeybdInput(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [("ki", _KeybdInput), ("_pad", ctypes.c_byte * 32)]


class _Input(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _InputUnion)]


KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_KEYBOARD = 1


class VisualExecutorError(RuntimeError):
    """Base error for coordinate execution."""


class VisualStaleError(VisualExecutorError):
    """Capture is old or the window moved/resized; locate again."""


class VisualPolicyError(VisualExecutorError):
    """The click was refused by policy/safety checks."""


def ensure_dpi_awareness() -> None:
    """Best-effort physical-pixel coordinate mode for this process."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        user32 = ctypes.windll.user32
        try:
            # PER_MONITOR_AWARE_V2 = -4
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            return
        except Exception:  # noqa: BLE001
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass


def _parse_hwnd(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = str(value or "").strip()
    if not text:
        raise VisualPolicyError("target window has no native handle")
    try:
        if text.lower().startswith("0x"):
            return int(text, 16)
        return int(text, 10)
    except ValueError:
        try:
            return int(text, 16)
        except ValueError as exc:
            raise VisualPolicyError("target window handle is invalid") from exc


class Win32VisualExecutor:
    """Real Win32 left-click at global physical pixels with safety checks."""

    name = "win32-mouse"

    def __init__(self, *, bounds_tolerance_px: int = 4):
        self.bounds_tolerance_px = max(0, int(bounds_tolerance_px))
        ensure_dpi_awareness()

    def available(self) -> bool:
        return sys.platform == "win32"

    def describe(self) -> dict:
        return {"name": self.name, "available": self.available(),
                "bounds_tolerance_px": self.bounds_tolerance_px,
                "input": "physical global screen coordinates; window hit-test verified"}

    def click(self, point: tuple[int, int], *, hwnd: Any, pid: int, window_bounds: Any) -> dict:
        if sys.platform != "win32":
            raise VisualPolicyError("the visual click executor is Windows-only")
        import ctypes

        user32 = ctypes.windll.user32
        b = Bounds.from_tuple(window_bounds)
        x, y = int(point[0]), int(point[1])
        if not point_in_bounds((x, y), b):
            raise VisualPolicyError("target point is outside the captured window bounds")
        handle = _parse_hwnd(hwnd)

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        if not user32.IsWindow(handle):
            raise VisualStaleError("target window no longer exists")
        if not user32.IsWindowVisible(handle):
            raise VisualStaleError("target window is no longer visible")
        rect = RECT()
        if not user32.GetWindowRect(handle, ctypes.byref(rect)):
            raise VisualStaleError("target window bounds could not be read")
        actual = (int(rect.left), int(rect.top),
                  int(rect.right - rect.left), int(rect.bottom - rect.top))
        tol = self.bounds_tolerance_px
        if any(abs(actual[i] - b.as_tuple()[i]) > tol for i in range(4)):
            raise VisualStaleError("target window moved or resized since capture; locate again")

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = POINT(x, y)
        user32.WindowFromPoint.argtypes = [POINT]
        user32.WindowFromPoint.restype = ctypes.c_void_p
        hit = user32.WindowFromPoint(pt)
        if not hit:
            raise VisualPolicyError("no window at the target point")
        hit_pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        user32.GetWindowThreadProcessId(ctypes.c_void_p(hit), ctypes.byref(hit_pid))
        if int(hit_pid.value) != int(pid):
            raise VisualPolicyError("the target point is covered by another process; refusing to click")
        # Also confirm the hit window is the target or one of its descendants.
        root = ctypes.windll.user32.GetAncestor
        root.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        root.restype = ctypes.c_void_p
        owner = root(ctypes.c_void_p(hit), 2)  # GA_ROOT = 2
        if int(owner or 0) not in (0, handle):
            raise VisualPolicyError("the target point is covered by another window; refusing to click")

        if not user32.SetCursorPos(x, y):
            raise VisualPolicyError("could not move the pointer")
        time.sleep(0.02)
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
        time.sleep(0.03)
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
        return {"ok": True, "backend": "win32-mouse", "point": [x, y],
                "window_bounds": list(b.as_tuple())}

    def type_text(self, text: str, *, hwnd: Any, pid: int, window_bounds: Any) -> dict:
        """Type Unicode text into the already-focused authorized window.

        Used only after the visual click focused the target. Re-validates the
        window handle/bounds and requires it to be the foreground root window
        so keystrokes cannot land in a different application. Control
        characters/newlines are refused; the text itself is never returned.
        """
        if sys.platform != "win32":
            raise VisualPolicyError("the visual typing executor is Windows-only")
        if not isinstance(text, str) or not text or len(text) > 200:
            raise VisualPolicyError("text must be 1..200 characters")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise VisualPolicyError("text must not contain control characters")
        user32 = ctypes.windll.user32
        b = Bounds.from_tuple(window_bounds)
        handle = _parse_hwnd(hwnd)

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        if not user32.IsWindow(handle):
            raise VisualStaleError("target window no longer exists")
        if not user32.IsWindowVisible(handle):
            raise VisualStaleError("target window is no longer visible")
        rect = RECT()
        if not user32.GetWindowRect(handle, ctypes.byref(rect)):
            raise VisualStaleError("target window bounds could not be read")
        actual = (int(rect.left), int(rect.top),
                  int(rect.right - rect.left), int(rect.bottom - rect.top))
        tol = self.bounds_tolerance_px
        if any(abs(actual[i] - b.as_tuple()[i]) > tol for i in range(4)):
            raise VisualStaleError("target window moved or resized since capture; locate again")
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        fg = user32.GetForegroundWindow()
        root = ctypes.windll.user32.GetAncestor
        root.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        root.restype = ctypes.c_void_p
        if int(root(ctypes.c_void_p(fg), 2) or 0) != handle:
            raise VisualPolicyError("target window is not the foreground window; refusing to type")

        user32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(_Input), ctypes.c_int]
        user32.SendInput.restype = ctypes.c_uint
        pressed = 0
        for ch in text:
            raw = ch.encode("utf-16-le")
            for i in range(0, len(raw), 2):
                unit = int.from_bytes(raw[i:i + 2], "little")
                for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                    inp = _Input(INPUT_KEYBOARD, _InputUnion(ki=_KeybdInput(0, unit, flags, 0, 0)))
                    sent = int(user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_Input)))
                    if sent != 1:
                        raise VisualExecutorError("the system refused a keyboard input event")
                pressed += 1
                time.sleep(0.004)
        return {"ok": True, "backend": "win32-keyboard", "typed_length": len(text),
                "input_events": pressed}


__all__ = [
    "VisualExecutorError",
    "VisualPolicyError",
    "VisualStaleError",
    "Win32VisualExecutor",
    "ensure_dpi_awareness",
]
