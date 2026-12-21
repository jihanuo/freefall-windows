"""Connects the gateway to the existing permission layer (V2, WP1).

This module is deliberately thin: it does not define a second permission
system. It wraps the trusted ``authorize(task_id, revision)`` callback the
Aivela runtime already owns (which checks the owner session, the task state
and the task revision) and an optional window-scope filter, and carries the
``scope_generation`` that bumps whenever permission or scope changes.
"""

from __future__ import annotations

from typing import Any, Callable


class ScopePolicy:
    """The gateway's view of the existing authorization."""

    def __init__(
        self,
        authorize: Callable[[str, int], bool] | None = None,
        window_allowed: Callable[[Any], bool] | None = None,
        *,
        scope_generation: int = 0,
    ):
        self._authorize = authorize
        self._window_allowed = window_allowed
        self.scope_generation = int(scope_generation)

    def authorize(self, task_id: str, revision: int) -> bool:
        if self._authorize is None:
            return False
        try:
            return bool(self._authorize(task_id, revision))
        except Exception:  # noqa: BLE001 - a failing check denies
            return False

    def window_allowed(self, info: Any) -> bool:
        if self._window_allowed is None:
            # Default: never observe our own process (the assistant's own
            # windows and overlay are excluded from model observation).
            try:
                import os

                return getattr(getattr(info, "key", None), "pid", None) != os.getpid()
            except Exception:  # noqa: BLE001
                return False
        try:
            return bool(self._window_allowed(info))
        except Exception:  # noqa: BLE001
            return False

    def bump_generation(self) -> int:
        self.scope_generation += 1
        return self.scope_generation


__all__ = ["ScopePolicy"]
