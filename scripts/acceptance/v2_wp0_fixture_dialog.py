"""A tiny dedicated Win32 dialog fixture for the V2 WP0 real-device probe.

Creates one top-level window with a normal edit (``public-fixture-value``) and
a real password edit (ES_PASSWORD, sentinel value) so the Cua Driver contract
can be checked for password scrubbing without touching any real application.

Prints one JSON line ``{"pid": ..., "hwnd": ...}`` on stdout once the window
exists, then pumps messages until the process is killed or the window closes.
Only used by scripts/acceptance/v2_wp0_cua_probe.py; not part of the product.
"""

from __future__ import annotations

import ctypes
import json
import sys
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
WS_CHILD = 0x40000000
ES_AUTOHSCROLL = 0x0080
ES_PASSWORD = 0x0020
BS_PUSHBUTTON = 0x00000000
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_CLOSE = 0x0010
WM_SETTEXT = 0x000C
IDC_CLOSE = 103
IDC_PUBLIC = 101
IDC_PASSWORD = 102

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.DestroyWindow.argtypes = [wintypes.HWND]
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


def main() -> int:
    title = sys.argv[1] if len(sys.argv) > 1 else "Aivela WP0 Fixture Dialog"
    sentinel = "s3cret-sentinel-DO-NOT-READ"
    hinst = kernel32.GetModuleHandleW(None)

    @WNDPROC
    def proc(hwnd, msg, wparam, lparam):
        if msg == WM_COMMAND and (wparam & 0xFFFF) == IDC_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    cls = WNDCLASSEXW()
    cls.cbSize = ctypes.sizeof(WNDCLASSEXW)
    cls.lpfnWndProc = proc
    cls.hInstance = hinst
    cls.lpszClassName = "AivelaWp0FixtureDialog"
    if not user32.RegisterClassExW(ctypes.byref(cls)):
        err = ctypes.get_last_error()
        if err not in (0, 1410):  # class already registered is fine
            print(json.dumps({"error": f"RegisterClassExW failed: {err}"}))
            return 1

    hwnd = user32.CreateWindowExW(
        0, "AivelaWp0FixtureDialog", title,
        WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        80, 80, 520, 260,
        None, None, hinst, None,
    )
    if not hwnd:
        print(json.dumps({"error": f"CreateWindowExW failed: {ctypes.get_last_error()}"}))
        return 1

    def child(cls_name, text, style, cid, x, y, w, h):
        handle = user32.CreateWindowExW(
            0, cls_name, text, WS_CHILD | WS_VISIBLE | style,
            x, y, w, h, hwnd, ctypes.c_void_p(cid), hinst, None,
        )
        if not handle:
            raise OSError(f"child {cls_name} failed: {ctypes.get_last_error()}")
        return handle

    child("STATIC", "Public note:", 0, 0, 20, 20, 200, 20)
    public = child("EDIT", "public-fixture-value", ES_AUTOHSCROLL, IDC_PUBLIC, 20, 44, 460, 24)
    child("STATIC", "Password:", 0, 0, 20, 84, 200, 20)
    password = child("EDIT", sentinel, ES_AUTOHSCROLL | ES_PASSWORD, IDC_PASSWORD, 20, 108, 460, 24)
    child("BUTTON", "Close", BS_PUSHBUTTON, IDC_CLOSE, 400, 160, 80, 28)

    # The edit texts were set by CreateWindowExW (WM_SETTEXT at creation).
    _ = (public, password)

    print(json.dumps({"pid": kernel32.GetCurrentProcessId(), "hwnd": int(hwnd)}), flush=True)

    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
