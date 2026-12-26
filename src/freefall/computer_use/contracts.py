"""Shared contracts for structured computer use (V2, WP1).

These types are brand-free and driver-neutral: the Cua Driver adapter, the
legacy Freefall adapter and test fakes speak the same vocabulary. Nothing in
this package imports ``aivela``.

The model never sees the private identifiers here (native HWND, driver
snapshot ids, element tokens); the gateway keeps those and projects opaque
``window_id`` / ``entity_id`` values plus a ``state_revision``.
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

SCHEMA_VERSION = "aivela.desktop.v2"

# Observation completeness.
COMPLETE = "complete"
PARTIAL = "partial"
UNAVAILABLE = "unavailable"

# Window status in the registry.
FRESH = "fresh"
STALE = "stale"
UNKNOWN = "unknown"
GONE = "gone"
CLOSED = "closed"

# Typed actions the gateway accepts. Actions are a closed enum: the model
# cannot invent a new verb or smuggle a shell command through an argument.
ACTIONS = (
    "invoke",
    "click",
    "set_value",
    "type_text",
    "press_key",
    "hotkey",
    "scroll",
    "select",
    "toggle",
    "expand",
    "launch",
)
ENTITY_ACTIONS = frozenset({"invoke", "click", "set_value", "type_text", "select", "toggle", "expand"})
WINDOW_ACTIONS = frozenset({"press_key", "hotkey", "scroll", "type_text", "launch"})

# Action results (contract section 7.2): "sent" is never reported as success.
STATUS_VERIFIED = "verified"
STATUS_UNVERIFIED = "executed_unverified"
STATUS_FAILED = "failed"
STATUS_REFUSED = "refused"
STATUS_STALE = "stale"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_UNKNOWN = "unknown"
STATUS_PARTIAL = "partial"
STATUS_NEEDS_CONFIRMATION = "needs_confirmation"

# Control names that must not be invoked silently (batch or single action).
SENSITIVE_HINTS = (
    "send",
    "delete",
    "remove",
    "pay",
    "purchase",
    "submit",
    "transfer",
    "checkout",
    "发送",
    "删除",
    "移除",
    "支付",
    "付款",
    "提交",
    "转账",
    "购买", "下单", "结账", "汇款", "捐款", "转发", "发布", "群发", "发帖", "投递",
    "签名", "签署", "签约", "授权扣款", "确认订单", "清空", "永久移除", "回收站",
    "付款码", "身份证号", "信用卡", "验证码", "密钥", "口令",
)

# Unicode word boundaries in Python include Chinese characters. Use Latin-only
# guards for mixed-language labels, while avoiding matches like "design".
_COMMIT_LABEL = re.compile(
    r"(?<![a-z])(?:buy|order now|place order|donate|purchase|checkout|check out|subscribe|"
    r"sign|sign up|signature|sign document|post|publish|reply|forward|trash|erase|discard|"
    r"credit card|cvv|cvc|security code|passcode|private key|one[- ]time (?:code|password))(?![a-z])"
)



class ComputerUseError(RuntimeError):
    """Base for driver/gateway failures. The message is safe to show."""


class DriverUnavailable(ComputerUseError):
    """The driver binary is missing, refused to start or is not interactive."""


class DriverContractMismatch(ComputerUseError):
    """The running driver does not expose the locked tool surface."""


class StaleState(ComputerUseError):
    """The window's tree changed since the caller's snapshot/revision."""


class AmbiguousTarget(ComputerUseError):
    """More than one element matches; never auto-picked."""


class Refused(ComputerUseError):
    """The request is not allowed (authorization, scope or policy)."""


class NotFound(ComputerUseError):
    """No such window or entity in the current state."""


class InvalidArguments(ComputerUseError):
    """A malformed tool argument."""


class DriverTimeout(ComputerUseError):
    """The driver did not answer in time."""


@dataclass(frozen=True)
class WindowKey:
    """A concrete window instance on the desktop.

    ``process_start`` is the process creation time (an identity fence: a
    restarted app is a new process even with the same pid). ``lifecycle``
    increments when a window handle of the same process reappears after it
    was closed.
    """

    platform: str
    desktop_session: str
    pid: int
    process_start: str
    native_window_id: str
    lifecycle: int = 1

    def key(self) -> str:
        return (
            f"{self.platform}:{self.desktop_session}:{self.pid}:{self.process_start}:"
            f"{self.native_window_id}:{self.lifecycle}"
        )

    def as_dict(self) -> dict:
        return {
            "platform": self.platform,
            "desktop_session": self.desktop_session,
            "pid": self.pid,
            "process_start": self.process_start,
            "native_window_id": self.native_window_id,
            "lifecycle": self.lifecycle,
        }


@dataclass(frozen=True)
class SnapshotHandle:
    """Which driver snapshot and tree revision an observation came from."""

    backend: str
    driver_generation: str
    window: WindowKey
    snapshot_id: str | None
    tree_revision: str | int | None

    def as_dict(self) -> dict:
        return {
            "backend": self.backend,
            "driver_generation": self.driver_generation,
            "window": self.window.key(),
            "snapshot_id": self.snapshot_id,
            "tree_revision": self.tree_revision,
        }


@dataclass(frozen=True)
class WindowInfo:
    """One top-level window as the driver sees it."""

    key: WindowKey
    title: str
    app_name: str
    bounds: tuple[int, int, int, int] | None = None
    is_on_screen: bool = True
    minimized: bool = False
    z_index: int | None = None
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "title": self.title,
            "app": self.app_name,
            "bounds": list(self.bounds) if self.bounds else None,
            "is_on_screen": self.is_on_screen,
            "minimized": self.minimized,
            "z_index": self.z_index,
        }


@dataclass
class WindowObservation:
    """A structured observation of one window (never pixels)."""

    handle: SnapshotHandle
    sampled_monotonic_ns: int
    completeness: str
    elements: list[dict]
    source: str
    reason: str | None = None
    total_elements: int | None = None
    returned_elements: int | None = None
    window_title: str | None = None
    app_name: str | None = None
    bounds: tuple[int, int, int, int] | None = None
    extra: dict = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.completeness == COMPLETE


@dataclass
class DriverCapabilities:
    """What a driver actually offers; capability negotiation, not a promise."""

    structured: bool = True
    background: bool = False
    verification: str = "none"  # none | partial | readback
    screenshots: bool = False
    browser: bool = False
    launch: bool = False
    backend: str = "unknown"


class ComputerDriver(Protocol):
    """The port every computer driver implements (Cua, legacy, fakes)."""

    generation: str
    capabilities: DriverCapabilities

    async def start(self) -> None: ...

    async def close(self) -> None: ...

    async def list_windows(self, scope: Any = None) -> list[WindowInfo]: ...

    async def observe_window(
        self,
        window: WindowKey,
        *,
        query: str | None = None,
        max_elements: int | None = None,
        since: str | None = None,
        session: str | None = None,
    ) -> WindowObservation: ...

    async def invoke(
        self,
        window: WindowKey,
        target: dict,
        action: str,
        args: dict,
        *,
        preconditions: dict | None = None,
        session: str | None = None,
    ) -> dict: ...

    async def verify(
        self,
        window: WindowKey,
        expect: list[dict],
        *,
        timeout_ms: int = 1000,
        session: str | None = None,
    ) -> dict: ...


def monotonic_ns() -> int:
    return time.monotonic_ns()


def looks_password_field(element: dict) -> bool:
    """The shared second fence for password-like controls.

    The driver flags ``is_password``; id/name hints catch providers that do
    not. A password value is never kept by the environment.
    """
    if element.get("is_password") or element.get("secure"):
        return True
    role = str(element.get("role") or "").lower()
    if "password" in role:
        return True
    haystack = " ".join(
        str(element.get(k) or "")
        for k in ("name", "label", "title", "automation_id", "id", "placeholder", "help")
    ).lower()
    return any(hint in haystack for hint in ("password", "passwd", "密码", "パスワード"))


def sensitive_target(name: str | None) -> bool:
    """True when a control's name reads like an irreversible action."""
    if not name:
        return False
    low = unicodedata.normalize("NFKC", name).casefold()
    return any(hint in low for hint in SENSITIVE_HINTS) or bool(_COMMIT_LABEL.search(low))


__all__ = [
    "ACTIONS",
    "AmbiguousTarget",
    "COMPLETE",
    "CLOSED",
    "ComputerDriver",
    "ComputerUseError",
    "DriverCapabilities",
    "DriverContractMismatch",
    "DriverTimeout",
    "DriverUnavailable",
    "ENTITY_ACTIONS",
    "FRESH",
    "GONE",
    "InvalidArguments",
    "NotFound",
    "PARTIAL",
    "Refused",
    "SCHEMA_VERSION",
    "SENSITIVE_HINTS",
    "STATUS_AMBIGUOUS",
    "STATUS_FAILED",
    "STATUS_NEEDS_CONFIRMATION",
    "STATUS_PARTIAL",
    "STATUS_REFUSED",
    "STATUS_STALE",
    "STATUS_UNKNOWN",
    "STATUS_UNVERIFIED",
    "STATUS_VERIFIED",
    "STALE",
    "SnapshotHandle",
    "StaleState",
    "UNAVAILABLE",
    "UNKNOWN",
    "WINDOW_ACTIONS",
    "WindowInfo",
    "WindowKey",
    "WindowObservation",
    "looks_password_field",
    "monotonic_ns",
    "sensitive_target",
]
