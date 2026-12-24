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
import hashlib
import sys
import threading
import time

from .contracts import ComputerUseError

LEASE_NAME = "Local\\AivelaFreefallDesktopInput"
DEFAULT_LEASE_TIMEOUT_S = 8.0
_POLL_S = 0.01

# Cross-process per-resource write mutexes live in the per-session (``Local\``)
# kernel namespace, named from the canonical resource key. The hash keeps
# names short and free of characters that are invalid in kernel object names.
RESOURCE_MUTEX_PREFIX = "Local\\AivelaRes_"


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


def resource_mutex_name(canonical_key: str, prefix: str = RESOURCE_MUTEX_PREFIX) -> str:
    """Stable OS mutex name for one canonical resource key."""
    digest = hashlib.sha256(str(canonical_key).encode("utf-8")).hexdigest()
    return f"{prefix}{digest}"


class _NamedGate:
    __slots__ = ("lock", "refs")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.refs = 0


_gates_guard = threading.Lock()
_gates: dict[str, _NamedGate] = {}


def _gate_acquire(name: str) -> _NamedGate | None:
    """Take the in-process gate for ``name`` non-blockingly (thread/task safe)."""
    with _gates_guard:
        gate = _gates.get(name)
        if gate is None:
            gate = _NamedGate()
            _gates[name] = gate
        gate.refs += 1
    if gate.lock.acquire(blocking=False):
        return gate
    _gate_unref(name)
    return None


def _gate_unref(name: str) -> None:
    with _gates_guard:
        gate = _gates.get(name)
        if gate is None:
            return
        gate.refs -= 1
        if gate.refs <= 0:
            _gates.pop(name, None)


def active_resource_gates() -> dict[str, int]:
    """Diagnostics for tests: mutex names currently registered in-process."""
    with _gates_guard:
        return {name: gate.refs for name, gate in _gates.items()}


class NamedResourceMutex:
    """Non-blocking cross-process OS mutex for one canonical resource key.

    ``try_acquire`` never blocks the event loop or a thread: it takes one
    non-blocking in-process ``threading.Lock`` (so multiple scheduler
    instances / threads inside this process are serialised even though the
    Windows named mutex is thread-reentrant), then a zero-timeout wait on the
    named Windows mutex (``Local\\AivelaRes_<sha256(canonical_key)>``). The
    caller polls ``try_acquire`` asynchronously until its deadline.

    ``release`` is idempotent and always closes the OS handle. On non-Windows
    platforms the OS layer is skipped (in-process gate only), mirroring
    ``MachineWriteLease``'s best-effort behavior.
    """

    def __init__(self, key: str, *, name: str | None = None):
        self.key = str(key)
        self.name = name or resource_mutex_name(self.key)
        self._handle = None
        self._gate: _NamedGate | None = None
        self._gate_name: str | None = None

    @property
    def held(self) -> bool:
        return self._gate is not None

    @property
    def handle(self) -> object | None:
        return self._handle

    def try_acquire(self) -> bool:
        if self._gate is not None:
            return True
        gate = _gate_acquire(self.name)
        if gate is None:
            return False
        k32 = _kernel32()
        if k32 is None:
            self._gate = gate
            self._gate_name = self.name
            return True
        handle = None
        try:
            handle = k32.CreateMutexW(None, False, self.name)
            if not handle:
                # Missing kernel object must not block every write action;
                # keep the in-process gate as the fence.
                self._gate = gate
                self._gate_name = self.name
                return True
            result = int(k32.WaitForSingleObject(handle, 0))
            if result in (0x00000000, 0x00000080):  # WAIT_OBJECT_0, WAIT_ABANDONED
                self._handle = handle
                self._gate = gate
                self._gate_name = self.name
                return True
            k32.CloseHandle(handle)
            handle = None
        except Exception:  # noqa: BLE001 - best effort OS fence
            if handle:
                try:
                    k32.CloseHandle(handle)
                except Exception:  # noqa: BLE001
                    pass
            self._gate = gate
            self._gate_name = self.name
            return True
        gate.lock.release()
        _gate_unref(self.name)
        return False

    def release(self) -> None:
        if self._gate is None:
            return
        gate, name = self._gate, self._gate_name or self.name
        self._gate = None
        self._gate_name = None
        handle, self._handle = self._handle, None
        k32 = _kernel32()
        try:
            if handle is not None and k32 is not None:
                try:
                    k32.ReleaseMutex(handle)
                finally:
                    k32.CloseHandle(handle)
        finally:
            gate.lock.release()
            _gate_unref(name)


def try_hold_resource_for_test(key: str, hold_s: float = 0.3,
                               name: str | None = None) -> tuple[float, float]:
    """Synchronous helper for child-process tests: hold one resource mutex.

    Polls non-blockingly (up to 5 s) for the same named mutex the scheduler
    uses, sleeps ``hold_s``, then releases and returns (start, end) wall times.
    """
    mutex = NamedResourceMutex(key, name=name)
    deadline = time.monotonic() + 5.0
    while not mutex.try_acquire():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"could not acquire resource mutex for {key!r}")
        time.sleep(0.01)
    start = time.time()
    try:
        time.sleep(hold_s)
    finally:
        mutex.release()
    end = time.time()
    return start, end


__all__ = [
    "DesktopBusy",
    "LEASE_NAME",
    "MachineWriteLease",
    "NamedResourceMutex",
    "RESOURCE_MUTEX_PREFIX",
    "active_resource_gates",
    "resource_mutex_name",
    "try_hold_for_test",
    "try_hold_resource_for_test",
]
