"""V3 AppAdapter protocol and plain data models for app-specific adapters.

Adapters wrap existing low-level capabilities (Cua UIA, Office COM, browser
CDP, visual fallback) behind one contract. All methods exchange plain data and
never hand COM/driver objects across threads. ``act`` must be called through
the Gateway authorization/journal/confirmation path; an adapter's own return
status is evidence, never a permission or an unconditional "success".
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

ERROR_KINDS = ("unsupported", "stale", "disabled", "ambiguous", "timeout", "policy_refused", "unknown", "failed")
RESULT_STATUSES = ("ok", "refused", "stale", "ambiguous", "needs_confirmation", "timeout", "unknown", "failed", "unsupported")


@dataclass(frozen=True)
class AppCapabilities:
    app_id: str
    adapter_id: str
    framework: str = ""
    structured: bool = False
    background_input: bool = False
    verification: str = "none"
    supports_visual: bool = False
    operations: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id, "adapter_id": self.adapter_id, "framework": self.framework,
            "structured": self.structured, "background_input": self.background_input,
            "verification": self.verification, "supports_visual": self.supports_visual,
            "operations": list(self.operations), "details": dict(self.details),
        }


@dataclass(frozen=True)
class ActionSpec:
    action: str
    window_id: str | None = None
    entity_id: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    expected_revision: int | None = None
    verify: Any = None
    source: str = "structured"  # structured | visual | com | dom | api


@dataclass(frozen=True)
class AdapterObservation:
    window_id: str
    document_id: str = ""
    revision: int = 0
    source: str = "adapter"
    coordinate_space: str = "global_physical_px"
    complete: bool = True
    controls: tuple[dict[str, Any], ...] = ()
    visual_marks: tuple[dict[str, Any], ...] = ()
    text: str = ""
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id, "document_id": self.document_id, "revision": self.revision,
            "source": self.source, "coordinate_space": self.coordinate_space, "complete": self.complete,
            "controls": [dict(c) for c in self.controls], "visual_marks": [dict(m) for m in self.visual_marks],
            "text": self.text[:4000], "reason": self.reason,
        }


@dataclass(frozen=True)
class AdapterVerification:
    status: str  # satisfied | unsatisfied | unknown
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "evidence": dict(self.evidence)}


@dataclass(frozen=True)
class AdapterResult:
    status: str  # ok/refused/stale/ambiguous/needs_confirmation/timeout/unknown/failed/unsupported
    effect: str = "none"  # none | confirmed | unconfirmed
    reason: str = ""
    revision: int | None = None
    verification: AdapterVerification | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in RESULT_STATUSES:
            raise ValueError(f"unknown adapter result status: {self.status!r}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "effect": self.effect, "reason": self.reason, "revision": self.revision,
            "verification": self.verification.as_dict() if self.verification else None,
            "evidence": dict(self.evidence),
        }


@runtime_checkable
class AppAdapter(Protocol):
    app_id: str
    adapter_id: str
    priority: int
    frameworks: tuple[str, ...]

    def available(self) -> bool: ...
    def probe(self, window: Any = None) -> AppCapabilities: ...
    async def observe(self, ctx: Any, window_id: str, *, query: str | None = None) -> AdapterObservation: ...
    async def act(self, ctx: Any, action: ActionSpec) -> AdapterResult: ...
    async def verify(self, ctx: Any, expect: Any) -> AdapterVerification: ...
    def invalidate(self, *, window_id: str | None = None, document_id: str | None = None, reason: str = "") -> None: ...


class AdapterError(RuntimeError):
    """Safe, structured adapter error (never contains secret values)."""

    def __init__(self, kind: str, message: str):
        if kind not in ERROR_KINDS:
            kind = "failed"
        super().__init__(message[:300])
        self.kind = kind


__all__ = [
    "ActionSpec",
    "AdapterError",
    "AdapterObservation",
    "AdapterResult",
    "AdapterVerification",
    "AppAdapter",
    "AppCapabilities",
    "ERROR_KINDS",
    "RESULT_STATUSES",
]
