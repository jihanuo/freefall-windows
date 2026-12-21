"""Cross-process desktop write lease (WP4/WP5 input serialization).

Two runtimes on the same Windows session (for example Aivela and Freefall)
must not inject keyboard/mouse input at the same time. Every dispatched
structured action holds a session-scoped named mutex
(``Local\\AivelaFreefallDesktopInput``) for the short window between the
stale-revision check and the driver call. UIA/background writes barely notice
the lease; foreground-capable drivers that later route through it cannot
overlap two brands' writes.

Inside one process the named Windows mutex is re-entrant per thread, so an
in-process ``threading.Lock`` (acquired non-blocking in an async poll loop) is
held first as well; the OS mutex then serializes across processes. Neither
acquisition blocks the event loop.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time

from .contracts import ComputerUseError

LEASE_NAME = "Local\\AivelaFreefallDesktopInput"
DEFAULT_LEASE_TIMEOUT_S = 8.0
_POLL_S = 0.01


class DesktopBusy(ComputerUseError):
    """Another writer on this desktop session holds the input lease."""


_thread_lock = threading.Lock()


def _kernel32():
    if sys.platform != "win32":
        return None
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    k32.ReleaseMutex.argtypes = [ctypes.c_void_p]
    k32.ReleaseMutex.restype = ctypes.c_bool
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_bool
    return k32


class MachineWriteLease:
    """Async context manager for one short desktop-write critical section."""

    def __init__(self, name: str = LEASE_NAME, timeout_s: float = DEFAULT_LEASE_TIMEOUT_S):
        self.name = name
        self.timeout_s = max(0.0, float(timeout_s))
        self._handle = None

    async def __aenter__(self) -> "MachineWriteLease":
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout_s
        while True:
            if _thread_lock.acquire(blocking=False):
                if self._acquire_os():
                    return self
                _thread_lock.release()
            if loop.time() >= deadline:
                raise DesktopBusy("another desktop writer holds the input lease")
            await asyncio.sleep(_POLL_S)

    async def __aexit__(self, exc_type, exc, tb) -> None:
        try:
            self._release_os()
        finally:
            _thread_lock.release()

    def _acquire_os(self) -> bool:
        k32 = _kernel32()
        if k32 is None:
            return True
        try:
            handle = k32.CreateMutexW(None, False, self.name)
            if not handle:
                # Without a mutex we keep the in-process serialization; a
                # missing kernel object must not block every action.
                return True
            result = int(k32.WaitForSingleObject(handle, 0))
            if result in (0x00000000, 0x00000080):  # WAIT_OBJECT_0, WAIT_ABANDONED
                self._handle = handle
                return True
            k32.CloseHandle(handle)
            return False
        except Exception:  # noqa: BLE001 - best effort OS fence
            return True

    def _release_os(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        k32 = _kernel32()
        if k32 is None:
            return
        try:
            k32.ReleaseMutex(handle)
        finally:
            k32.CloseHandle(handle)


def try_hold_for_test(name: str = LEASE_NAME, hold_s: float = 0.3) -> float:
    """Synchronous helper used by the acceptance probe / tests in a child
    process: hold the same named lease for ``hold_s`` and return timestamps."""
    k32 = _kernel32()
    handle = None
    if k32 is not None:
        handle = k32.CreateMutexW(None, False, name)
        if handle:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if int(k32.WaitForSingleObject(handle, 0)) in (0x00000000, 0x00000080):
                    break
                time.sleep(0.01)
    start = time.time()
    time.sleep(hold_s)
    end = time.time()
    if handle:
        k32.ReleaseMutex(handle)
        k32.CloseHandle(handle)
    return start, end


__all__ = ["DesktopBusy", "LEASE_NAME", "MachineWriteLease", "try_hold_for_test"]
