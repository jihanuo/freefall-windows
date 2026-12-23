"""Continuous desktop refresh for structured subscriptions (V2-R1 / R2).

The gateway's read tools refresh on demand; subscriptions need the registry
to keep observing in the background so a model turn or a watching UI sees
changes made while nobody called observe. This module adds a small bounded
coordinator over the existing :class:`DesktopRegistry` and driver serial
channel (no second store, no second driver, no second event loop):

- only windows with an active subscription are ever refreshed in the
  background; with no subscriptions the loop is idle (no driver reads);
- per-window refreshes are coalesced and serialized through the gateway's
  existing per-window lock: one inflight refresh per window, dirty bursts
  collapse into one pass;
- the period is bounded (default 0.5 s for subscribed windows) and failures
  mark the window stale via the registry, never deleting the last good tree;
- follow annotations bound to subscribed entities are updated from the same
  fresh observation, and removed when the entity turns stale/gone.

The WinEvent dirty hint exists in ``clients/windows``; wiring that event
stream into this process is a follow-up (the periodic subscribed refresh is
the correctness floor and the ``mark_dirty`` entry point is ready for it).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

DEFAULT_SUBSCRIBED_INTERVAL_S = 0.5
MIN_INTERVAL_S = 0.05
DEFAULT_DIRTY_DEBOUNCE_S = 0.10


class RefreshCoordinator:
    def __init__(
        self,
        gateway: Any,
        *,
        interval_s: float = DEFAULT_SUBSCRIBED_INTERVAL_S,
        dirty_debounce_s: float = DEFAULT_DIRTY_DEBOUNCE_S,
    ):
        self.gateway = gateway
        self.interval_s = max(MIN_INTERVAL_S, float(interval_s))
        self.dirty_debounce_s = max(0.0, min(0.5, float(dirty_debounce_s)))
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._closed = False
        self._dirty: set[str] = set()
        self._dirty_ready_at: float | None = None
        self._next_due: dict[str, float] = {}
        self.refreshes = 0
        self.refresh_failures = 0
        self.dirty_marks = 0
        self.coalesced = 0

    # ------------------------------------------------------------- life
    def start(self) -> None:
        if self._task is not None or self._closed:
            return
        self._task = asyncio.create_task(self._run(), name="computer-use-refresh")

    async def close(self) -> None:
        self._closed = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def wake(self) -> None:
        self._wake.set()

    def mark_dirty(self, window_id: str) -> None:
        """Hint that a window changed; coalesced until its next refresh slot."""
        if not isinstance(window_id, str) or not window_id:
            return
        if window_id in self._dirty:
            self.coalesced += 1
        if not self._dirty or self._dirty_ready_at is None:
            # Coalesce a burst of WinEvents into one refresh after 100 ms
            # (guide R2: 80-150 ms); the first mark sets the deadline.
            self._dirty_ready_at = time.monotonic() + self.dirty_debounce_s
        self._dirty.add(window_id)
        self.dirty_marks += 1
        self._wake.set()

    # ------------------------------------------------------------- state
    def _subscriptions(self) -> dict[str, dict]:
        return getattr(self.gateway, "_subscriptions", {})

    def active_windows(self) -> set[str]:
        now = time.monotonic()
        windows: set[str] = set()
        for sub in self._subscriptions().values():
            if float(sub.get("expires_at", 0.0)) > now and isinstance(sub.get("window_id"), str):
                windows.add(sub["window_id"])
        return windows

    def active(self) -> bool:
        return bool(self._task is not None and not self._task.done())

    # ------------------------------------------------------------- work
    async def refresh_window(self, window_id: str) -> bool:
        """One bounded refresh of an authorized subscribed window."""
        env = self.gateway.env
        if window_id not in env.windows:
            return False
        try:
            result = await self.gateway._refresh(window_id)
        except Exception:  # noqa: BLE001 - a failed refresh is stale, not a crash
            self.refresh_failures += 1
            return False
        self.refreshes += 1
        if isinstance(result, dict) and result.get("status") in ("stale", "unknown_window"):
            self.refresh_failures += 1
        self._sync_follow(window_id)
        return True

    def _sync_follow(self, window_id: str) -> None:
        hub = getattr(self.gateway, "presentation", None)
        if hub is None:
            return
        env = self.gateway.env
        state = env.window(window_id) if window_id in env.windows else None
        active = {a.get("entity_id") for a in hub.active_annotations() if a.get("follow") and a.get("window_id") == window_id}
        for entity_id in active:
            if not entity_id:
                continue
            res = env.resolve_entity(entity_id)
            if res.get("status") == "found" and state is not None and state.status == "fresh":
                rec = res["record"]
                hub.sync_entity(
                    entity_id,
                    rect_frame=rec.frame,
                    window_id=window_id,
                    state_revision=state.state_revision,
                    present=True,
                )
            else:
                hub.sync_entity(entity_id, rect_frame=None, window_id=window_id, state_revision=None, present=False)

    async def _run(self) -> None:
        while not self._closed:
            now = time.monotonic()
            self.gateway._prune_subscriptions(now)
            active = self.active_windows()
            dirty = self._dirty & active
            if dirty and self._dirty_ready_at is not None and now < self._dirty_ready_at:
                # A dirty burst is still settling: wait for the coalescing
                # window instead of issuing one refresh per WinEvent.
                wait = min(0.25, self._dirty_ready_at - now)
                self._wake.clear()
                try:
                    async with asyncio.timeout(max(0.005, wait)):
                        await self._wake.wait()
                except TimeoutError:
                    pass
                continue
            self._dirty -= dirty
            if not self._dirty:
                self._dirty_ready_at = None
            due = [w for w in sorted(active) if w in dirty or self._next_due.get(w, 0.0) <= now]
            if due:
                for window_id in due:
                    await self.refresh_window(window_id)
                    self._next_due[window_id] = time.monotonic() + self.interval_s
                self._wake.clear()
                await asyncio.sleep(0.01)
                continue
            for stale in list(self._next_due):
                if stale not in active:
                    self._next_due.pop(stale, None)
            if not active:
                # Idle: wait for a subscription/dirty wake; never read the desktop.
                self._wake.clear()
                try:
                    async with asyncio.timeout(0.5):
                        await self._wake.wait()
                except TimeoutError:
                    pass
                continue
            wait = min(self.interval_s, min((self._next_due.get(w, now) - now) for w in active)) if active else 0.5
            self._wake.clear()
            try:
                async with asyncio.timeout(max(0.02, min(0.25, wait))):
                    await self._wake.wait()
            except TimeoutError:
                pass


__all__ = ["DEFAULT_SUBSCRIBED_INTERVAL_S", "RefreshCoordinator"]
