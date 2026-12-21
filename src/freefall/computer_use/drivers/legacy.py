"""Legacy Freefall adapter (V1.2 compatibility and explicit fallback).

The old path speaks screenshot observations and Freefall command lines
(``act``) through the authenticated app Session; it has no structured tree
and no element tokens. This adapter exposes that path behind the same port
so a caller can deliberately choose the compatibility mode, and refuses
structured reads/writes instead of pretending the old #N table is a
long-lived entity identity.

It is never selected silently: the gateway must be constructed with it
explicitly (``FREEFALL_COMPUTER_USE=legacy`` is the old runtime, not this
adapter).
"""

from __future__ import annotations

import time
from typing import Any

from ..contracts import (
    DriverCapabilities,
    DriverUnavailable,
    SnapshotHandle,
    UNAVAILABLE,
    WindowKey,
    WindowObservation,
)


class LegacyDriver:
    """The verified Freefall ``observe`` / ``act`` path as a port adapter."""

    def __init__(self, session: Any, *, generation: str | None = None, scope: Any = None):
        self.session = session
        self.scope = scope
        self.generation = generation or f"legacy-{int(time.time())}"
        self.capabilities = DriverCapabilities(
            structured=False,
            background=True,
            verification="none",
            screenshots=True,
            browser=False,
            launch=False,
            backend="legacy",
        )
        self._closed = False

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        self._closed = True

    async def list_windows(self, scope: Any = None) -> list[Any]:
        # The old protocol binds one target app in the Session and carries no
        # window list; returning invented WindowKeys would be a placeholder
        # identity used for authorization, which V2 forbids.
        return []

    async def observe_window(self, window: WindowKey, **kwargs: Any) -> WindowObservation:
        handle = SnapshotHandle("legacy", self.generation, window, None, None)
        return WindowObservation(
            handle=handle,
            sampled_monotonic_ns=time.monotonic_ns(),
            completeness=UNAVAILABLE,
            elements=[],
            source="legacy",
            reason="the legacy Freefall path has no structured observation (use the legacy tools)",
        )

    async def invoke(
        self,
        window: WindowKey | None,
        target: dict,
        action: str,
        args: dict,
        *,
        preconditions: dict | None = None,
        session: str | None = None,
    ) -> dict:
        if action == "launch" or action == "invoke" or action == "set_value":
            # Legacy command lines only: this adapter performs a single
            # explicit fallback call through the verified Session path.
            lines = args.get("lines") if isinstance(args, dict) else None
            if isinstance(lines, list) and all(isinstance(line, str) for line in lines):
                return await self.act(lines)
        raise DriverUnavailable("the legacy driver only supports screenshot observe and act lines")

    async def act(self, lines: list[str]) -> dict:
        """The old path: session.call("act", lines=...), unchanged."""
        if self._closed:
            raise DriverUnavailable("the legacy driver is closed")
        if not isinstance(lines, list) or not lines or len(lines) > 12:
            raise DriverUnavailable("act takes 1..12 Freefall command lines")
        if self.session is None or not hasattr(self.session, "call"):
            raise DriverUnavailable("no app session is attached to the legacy driver")
        result = await self.session.call("act", lines=lines)
        return {"ok": True, "backend": "legacy", "status": "sent", "raw": result}

    async def observe(self) -> Any:
        """The old path: session.call("observe"), screenshot included."""
        if self._closed:
            raise DriverUnavailable("the legacy driver is closed")
        if self.session is None or not hasattr(self.session, "call"):
            raise DriverUnavailable("no app session is attached to the legacy driver")
        return await self.session.call("observe")

    async def verify(self, window: WindowKey, expect: list[dict], **kwargs: Any) -> dict:
        return {"status": "unknown", "backend": "legacy", "reason": "the legacy path has no verify_state"}


__all__ = ["LegacyDriver"]
