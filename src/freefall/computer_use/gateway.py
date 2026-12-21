"""Computer Use Gateway (V2, WP3/4): the trusted door between the model's
structured tools and the driver.

The model never names a task id, revision or scope: every call carries a
:class:`TaskContext` built by the trusted caller (the loopback task-control
entry) from the authenticated owner session and its active task binding.
Every call re-checks that binding through ``authorize(task_id, revision)``.

Write path (contract section 8.1)::

    authorize -> resolve target -> check state revision -> check control
    capability -> journal/sink -> driver.invoke -> refresh observation
    -> verify by read-back -> publish new state revision -> result envelope

A sent input event is never reported as success: without a verification
predicate the status is ``executed_unverified``.
"""

from __future__ import annotations

import asyncio
import itertools
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .contracts import (
    ACTIONS,
    COMPLETE,
    ENTITY_ACTIONS,
    FRESH,
    STATUS_AMBIGUOUS,
    STATUS_FAILED,
    STATUS_NEEDS_CONFIRMATION,
    STATUS_REFUSED,
    STATUS_STALE,
    STATUS_UNKNOWN,
    STATUS_UNVERIFIED,
    STATUS_VERIFIED,
    STALE,
    DriverUnavailable,
    InvalidArguments,
    NotFound,
    Refused,
    StaleState,
    WindowKey,
    sensitive_target,
)
from .environment import DEFAULT_CONTROL_LIMIT, DesktopRegistry, EntityRecord, WindowState
from .locking import DesktopBusy, MachineWriteLease

MAX_BATCH_ACTIONS = 8
MAX_SUBSCRIPTIONS = 32
DEFAULT_REFRESH_AGE_S = 2.0
DEFAULT_WAIT_MS = 5000
MAX_WAIT_MS = 10000
VERIFY_POLL_S = 0.15


@dataclass(frozen=True)
class TaskContext:
    """Trusted per-call context. Never built from model arguments."""

    task_id: str
    task_revision: int
    origin: str | None = None


def _sanitize_args(action: str, args: dict) -> dict:
    """Journal-friendly args: lengths instead of full typed text."""
    out: dict[str, Any] = {"action": action}
    for key, value in (args or {}).items():
        if key in ("value", "text") and isinstance(value, str):
            out[f"{key}_length"] = len(value)
        elif key in ("keys", "modifiers") and isinstance(value, list):
            out[key] = [str(v)[:32] for v in value][:8]
        elif isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = str(value)[:80] if isinstance(value, str) else value
    return out


def _check_action_capability(action: str, rec: EntityRecord) -> tuple[bool, str]:
    actions = {a.lower() for a in rec.actions}
    if action in ("invoke", "click"):
        return ("invoke" in actions, "control has no invoke action")
    if action == "set_value":
        return ("set_value" in actions, "control has no set_value action")
    if action == "select":
        return ("select" in actions, "control has no select action")
    if action == "toggle":
        return (bool(actions & {"toggle", "toggle_state"}), "control has no toggle action")
    if action == "expand":
        return ("expand" in actions, "control has no expand action")
    if action == "type_text":
        ok = bool(actions & {"text", "set_value"}) or rec.role.casefold() in (
            "document",
            "edit",
            "text_input",
            "textbox",
            "text",
        )
        return (ok, "control does not accept text input")
    return (False, f"action {action} does not target an element")


_SELECTOR_KEYS = frozenset({"role", "label_contains", "name"})


def _selector_matches(rec: EntityRecord, selector: dict) -> bool:
    if not isinstance(selector, dict):
        return False
    # Fail closed on unknown selector keys: a misspelled condition must not
    # silently match every control.
    if set(selector) - _SELECTOR_KEYS:
        return False
    role = selector.get("role")
    if isinstance(role, str) and role.strip() and rec.role.casefold() != role.strip().casefold():
        return False
    name = selector.get("name")
    if isinstance(name, str) and name.strip() and (rec.name or "").casefold() != name.strip().casefold():
        return False
    label = selector.get("label_contains")
    if isinstance(label, str) and label.strip():
        haystack = f"{rec.name or ''} {rec.role or ''}".casefold()
        if label.strip().casefold() not in haystack:
            return False
    return True


class ComputerUseGateway:
    """Structured read/write entry over one :class:`ComputerDriver`."""

    def __init__(
        self,
        driver: Any,
        *,
        environment: DesktopRegistry | None = None,
        authorize: Callable[[str, int], bool] | None = None,
        window_allowed: Callable[[Any], bool] | None = None,
        on_action: Callable[[dict], Any] | None = None,
        session_label: str = "aivela",
        max_elements: int = 500,
        allow_batch: bool = True,
        lease: MachineWriteLease | None = None,
    ):
        self.driver = driver
        self.env = environment or DesktopRegistry(driver_generation=getattr(driver, "generation", None))
        # Fail closed: without an authorize callback nothing is allowed.
        self.authorize = authorize or (lambda _task_id, _revision: False)
        self.window_allowed = window_allowed or (lambda info: True)
        self.on_action = on_action
        self.session_label = session_label
        self.max_elements = int(max_elements)
        self.allow_batch = bool(allow_batch)
        # Machine-session-wide input lease: two brands must not inject at once.
        self.lease = lease or MachineWriteLease()
        self._locks: dict[str, asyncio.Lock] = {}
        self._allowed_keys: set[str] = set()
        self._action_seq = itertools.count(1)
        self._subscriptions: dict[str, dict] = {}
        self._started = False
        self._closed = False

    # ---------------------------------------------------------------- life
    async def start(self) -> None:
        if self._started:
            return
        await self.driver.start()
        generation = getattr(self.driver, "generation", None)
        self.env.driver_generation = generation
        self._started = True

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.driver.close()
        except Exception:  # noqa: BLE001 - closing is best effort
            pass

    @property
    def capabilities(self) -> dict:
        caps = getattr(self.driver, "capabilities", None)
        return {
            "structured": bool(getattr(caps, "structured", True)),
            "background": bool(getattr(caps, "background", False)),
            "verification": str(getattr(caps, "verification", "none")),
            "screenshots": bool(getattr(caps, "screenshots", False)),
            "browser": bool(getattr(caps, "browser", False)),
            "launch": bool(getattr(caps, "launch", False)),
            "backend": str(getattr(caps, "backend", "unknown")),
            "driver_generation": getattr(self.driver, "generation", None),
            "batch": bool(self.allow_batch),
        }

    def set_scope_generation(self, generation: int) -> None:
        if self.env.set_scope_generation(generation):
            self._allowed_keys.clear()
            self._subscriptions.clear()

    def revoke(self, reason: str = "authorization revoked") -> None:
        self.env.revoke(reason)
        self._allowed_keys.clear()
        self._subscriptions.clear()

    def _require(self, ctx: TaskContext) -> None:
        if not isinstance(ctx, TaskContext) or not isinstance(ctx.task_id, str) or not ctx.task_id:
            raise Refused("no task binding for this call")
        if isinstance(ctx.task_revision, bool) or not isinstance(ctx.task_revision, int):
            raise Refused("invalid task revision")
        try:
            allowed = self.authorize(ctx.task_id, ctx.task_revision)
        except Exception:  # noqa: BLE001 - an authorization error is a refusal
            allowed = False
        if not allowed:
            raise Refused("not authorized for this task revision")
        if not self._started or self._closed:
            raise DriverUnavailable("the computer-use gateway is not available")

    def _lock(self, model_id: str) -> asyncio.Lock:
        lock = self._locks.get(model_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[model_id] = lock
        return lock

    def _allowed(self, key: WindowKey) -> bool:
        return key.key() in self._allowed_keys

    # ---------------------------------------------------------------- index
    async def _refresh_index(self) -> list[dict]:
        infos = await self.driver.list_windows(scope=None)
        allowed = []
        for info in infos:
            try:
                ok = bool(self.window_allowed(info))
            except Exception:  # noqa: BLE001 - a failing filter denies
                ok = False
            if ok:
                allowed.append(info)
        allowed_keys = {info.key.key() for info in allowed}
        # A window that is no longer authorized/discovered is gone from the
        # model-visible state (never a stale authorization).
        for model_id, state in list(self.env.windows.items()):
            if state.key.key() not in allowed_keys and state.status != "closed":
                self.env.mark_window_gone(model_id, reason="window is no longer listed")
        self._allowed_keys = allowed_keys
        for info in allowed:
            self.env.upsert_window(info)
        # Foreground-ish: the topmost on-screen allowed window (max z_index).
        on_screen = [i for i in allowed if i.is_on_screen and not i.minimized]
        if on_screen:
            top = max(on_screen, key=lambda i: (i.z_index if isinstance(i.z_index, int) else -10_000))
            model_id = self.env._key_to_id.get(top.key.key())
            if model_id:
                self.env.mark_foreground(model_id)
        return self.env.window_index()

    async def _ensure_index(self) -> None:
        if not self.env.windows or not self._allowed_keys:
            await self._refresh_index()

    async def _window_model(self, window_id: str | None) -> str:
        if window_id is None or window_id == "":
            await self._ensure_index()
            target = self.env.active_window or (next(iter(self.env.windows), None))
            if target is None:
                raise NotFound("no authorized window is available")
            return target
        if not isinstance(window_id, str) or len(window_id) > 64:
            raise InvalidArguments("window_id must be a short string")
        if window_id not in self.env.windows:
            await self._refresh_index()
        if window_id not in self.env.windows:
            raise NotFound(f"unknown window {window_id!r}")
        return window_id

    async def _refresh(self, model_id: str, *, query: str | None = None) -> dict:
        state = self.env.window(model_id)
        if not self._allowed(state.key):
            raise Refused("this window is outside the authorized scope")
        async with self._lock(model_id):
            try:
                obs = await self.driver.observe_window(
                    state.key,
                    query=None,
                    max_elements=self.max_elements,
                    session=self.session_label,
                )
            except DriverUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001 - a read failure keeps old state stale
                self.env.mark_stale(model_id, f"observe failed: {exc}")
                return {"status": "stale", "reason": str(exc)[:200]}
            return self.env.observe(model_id, obs)

    async def refresh(self, ctx: TaskContext, *, window_id: str | None = None) -> dict:
        self._require(ctx)
        target = await self._window_model(window_id)
        return await self._refresh(target)

    # ---------------------------------------------------------------- tools
    async def list_windows(self, ctx: TaskContext) -> dict:
        self._require(ctx)
        windows = await self._refresh_index()
        return {
            "status": "ok",
            "desktop_revision": self.env.desktop_revision,
            "scope_generation": self.env.scope_generation,
            "active_window": self.env.active_window,
            "windows": windows,
        }

    async def observe(
        self,
        ctx: TaskContext,
        *,
        window_id: str | None = None,
        query: str | None = None,
        since_revision: int | None = None,
        cursor: str | int | None = None,
        limit: int | None = None,
    ) -> dict:
        self._require(ctx)
        target = await self._window_model(window_id)
        await self._refresh(target)
        cur: int | None = None
        if cursor not in (None, ""):
            try:
                cur = int(str(cursor))
            except ValueError:
                raise InvalidArguments("cursor must be an integer string returned by an earlier observe") from None
        lim = limit if isinstance(limit, int) and not isinstance(limit, bool) else DEFAULT_CONTROL_LIMIT
        view = self.env.project(
            window_id=target,
            task_id=ctx.task_id,
            task_revision=ctx.task_revision,
            query=query if isinstance(query, str) else None,
            limit=lim,
            cursor=cur,
            include_values=True,
        )
        if since_revision is not None:
            if isinstance(since_revision, bool) or not isinstance(since_revision, int):
                raise InvalidArguments("since_revision must be an integer")
            view["changes"] = self.env.changes_since(since_revision, window_id=target)
        return view

    async def find(
        self,
        ctx: TaskContext,
        *,
        window_id: str | None = None,
        role: str | None = None,
        name: str | None = None,
        parent: str | None = None,
        limit: int = 20,
    ) -> dict:
        self._require(ctx)
        target = await self._window_model(window_id)
        state = self.env.window(target)
        age_ns = time.monotonic_ns() - (state.observed_at_ns or 0)
        if state.status != FRESH or state.snapshot is None or age_ns > DEFAULT_REFRESH_AGE_S * 1e9:
            await self._refresh(target)
        result = self.env.find(target, role=role, name=name, parent=parent, limit=limit)
        result["task_id"] = ctx.task_id
        return result

    async def read(self, ctx: TaskContext, *, entity_id: str, fields: list[str] | None = None) -> dict:
        self._require(ctx)
        if not isinstance(entity_id, str) or not entity_id or len(entity_id) > 64:
            raise InvalidArguments("entity_id must be a short string")
        res = self.env.resolve_entity(entity_id)
        if res["status"] != "found":
            return {"status": res["status"], "reason": res.get("reason"), "entity_id": entity_id}
        rec: EntityRecord = res["record"]
        state: WindowState = res["window"]
        wanted = fields if isinstance(fields, list) and fields else ["role", "name", "value", "enabled", "selected"]
        allowed = {"role", "name", "value", "enabled", "selected", "actions", "frame", "parent_path", "secure"}
        out: dict[str, Any] = {}
        for field in wanted:
            if not isinstance(field, str) or field not in allowed:
                continue
            if field == "value":
                out["value"] = None if rec.secure else rec.value
            elif field == "actions":
                out["actions"] = list(rec.actions)
            elif field == "frame":
                out["frame"] = list(rec.frame) if rec.frame else None
            else:
                out[field] = getattr(rec, field)
        if rec.secure:
            out["secure"] = True
        return {
            "status": "ok",
            "entity_id": rec.entity_id,
            "window_id": res["window_id"],
            "state_revision": state.state_revision,
            "fields": out,
        }

    # ---------------------------------------------------------------- verify
    def _eval_predicates(self, state: WindowState, expect: list[dict]) -> dict:
        complete = state.complete
        results: list[dict] = []
        overall = "satisfied"
        for pred in expect:
            if not isinstance(pred, dict):
                results.append({"status": "unknown", "reason": "malformed predicate"})
                overall = "unknown"
                continue
            if isinstance(pred.get("window"), dict):
                cond = pred["window"]
                ok: bool | None = True
                bounds = cond.get("bounds")
                if isinstance(bounds, dict) and state.bounds:
                    x, y, w, h = state.bounds
                    tol = float(bounds.get("tolerance_px") or 0)
                    exp = {"x": x, "y": y, "width": w, "height": h}
                    for key in ("x", "y", "width", "height"):
                        if key in bounds and abs(float(bounds[key]) - exp[key]) > tol:
                            ok = False
                exists = cond.get("exists")
                if exists is True and state.status in ("gone", "closed"):
                    ok = False
                status = "satisfied" if ok else "unsatisfied"
                results.append({"status": status, "scope": "window", "window_id": state.model_id})
            elif isinstance(pred.get("element"), dict):
                cond = pred["element"]
                selector = cond.get("selector") if isinstance(cond.get("selector"), dict) else {}
                matches = [r for r in state.entities.values() if _selector_matches(r, selector)]
                if not matches:
                    status = "unsatisfied" if complete else "unknown"
                    results.append({"status": status, "scope": "element", "matches": 0})
                else:
                    ok = False
                    for rec in matches:
                        good = True
                        if "value_equals" in cond and rec.value != cond["value_equals"]:
                            good = False
                        if "enabled" in cond and rec.enabled is not cond["enabled"]:
                            good = False
                        if "selected" in cond and rec.selected is not cond["selected"]:
                            good = False
                        if good:
                            ok = True
                            break
                    status = "satisfied" if ok else ("unsatisfied" if complete else "unknown")
                    results.append({"status": status, "scope": "element", "matches": len(matches)})
            else:
                results.append({"status": "unknown", "reason": "predicate needs element or window"})
                status = "unknown"
            if status == "unsatisfied":
                overall = "unsatisfied"
            elif status == "unknown" and overall != "unsatisfied":
                overall = "unknown"
        return {"status": overall, "predicates": results, "target": state.model_id, "complete": complete}

    async def verify(
        self,
        ctx: TaskContext,
        *,
        window_id: str | None = None,
        expect: list[dict],
        timeout_ms: int | None = None,
    ) -> dict:
        self._require(ctx)
        if not isinstance(expect, list) or not expect or len(expect) > 8:
            raise InvalidArguments("expect must be a list of 1 to 8 predicates")
        target = await self._window_model(window_id)
        await self._refresh(target)
        state = self.env.window(target)
        result = self._eval_predicates(state, expect)
        result["state_revision"] = state.state_revision
        result["source"] = "native_readback"
        result["task_id"] = ctx.task_id
        return result

    async def wait(
        self,
        ctx: TaskContext,
        *,
        window_id: str | None = None,
        expect: list[dict],
        timeout_ms: int | None = DEFAULT_WAIT_MS,
    ) -> dict:
        self._require(ctx)
        if not isinstance(expect, list) or not expect or len(expect) > 8:
            raise InvalidArguments("expect must be a list of 1 to 8 predicates")
        try:
            budget = int(timeout_ms if timeout_ms is not None else DEFAULT_WAIT_MS)
        except (TypeError, ValueError):
            raise InvalidArguments("timeout_ms must be an integer") from None
        budget = max(0, min(budget, MAX_WAIT_MS))
        target = await self._window_model(window_id)
        deadline = time.monotonic() + budget / 1000.0
        last: dict = {}
        while True:
            await self._refresh(target)
            state = self.env.window(target)
            last = self._eval_predicates(state, expect)
            last["state_revision"] = state.state_revision
            last["source"] = "native_readback"
            if last["status"] == "satisfied":
                return last
            if time.monotonic() >= deadline:
                last["status"] = "timeout" if last["status"] != "unsatisfied" else "unsatisfied"
                return last
            await asyncio.sleep(VERIFY_POLL_S)

    # ------------------------------------------------------------------ act
    async def act(
        self,
        ctx: TaskContext,
        *,
        action: str,
        entity_id: str | None = None,
        window_id: str | None = None,
        args: dict | None = None,
        expected_state_revision: int | None = None,
        verify: Any = None,
        _allow_sensitive: bool = False,
    ) -> dict:
        self._require(ctx)
        if not isinstance(action, str) or action not in ACTIONS:
            raise InvalidArguments(f"action must be one of {', '.join(ACTIONS)}")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise InvalidArguments("args must be an object")
        action_id = f"act_{next(self._action_seq):03d}_{uuid.uuid4().hex[:6]}"

        # Resolve the window and (for element actions) the entity.
        rec: EntityRecord | None = None
        state: WindowState | None = None
        model_id: str | None = None
        if entity_id is not None:
            if not isinstance(entity_id, str) or not entity_id or len(entity_id) > 64:
                raise InvalidArguments("entity_id must be a short string")
            res = self.env.resolve_entity(entity_id)
            status = res["status"]
            if status == "stale":
                return {"action_id": action_id, "status": STATUS_STALE, "effect": "none", "reason": res.get("reason")}
            if status == "ambiguous":
                return {"action_id": action_id, "status": STATUS_AMBIGUOUS, "effect": "none", "reason": res.get("reason")}
            if status != "found":
                return {"action_id": action_id, "status": "not_found", "effect": "none", "reason": res.get("reason") or "entity not found"}
            rec = res["record"]
            state = res["window"]
            model_id = res["window_id"]
            if window_id is not None and window_id != model_id:
                return {"action_id": action_id, "status": STATUS_REFUSED, "effect": "none", "reason": "the entity belongs to another window"}
        elif window_id is not None or action != "launch":
            model_id = await self._window_model(window_id)
            state = self.env.window(model_id)

        if action != "launch" and state is None:
            return {"action_id": action_id, "status": "not_found", "effect": "none", "reason": "no target window"}

        if state is not None:
            if not self._allowed(state.key):
                return {"action_id": action_id, "status": STATUS_REFUSED, "effect": "none", "reason": "window is outside the authorized scope"}
            if state.status != FRESH:
                status = STATUS_STALE if state.status == STALE else ("not_found" if state.status in ("gone", "closed") else STATUS_UNKNOWN)
                return {"action_id": action_id, "status": status, "effect": "none", "reason": f"window is {state.status}"}
            if expected_state_revision is not None:
                if isinstance(expected_state_revision, bool) or not isinstance(expected_state_revision, int):
                    raise InvalidArguments("expected_state_revision must be an integer")
                if expected_state_revision != state.state_revision:
                    return {
                        "action_id": action_id,
                        "status": STATUS_STALE,
                        "effect": "none",
                        "reason": f"state revision is {state.state_revision}, not {expected_state_revision}",
                        "state_revision": state.state_revision,
                        "next": "observe",
                    }

        pre: dict = {}
        if state is not None and state.snapshot is not None:
            pre = {
                "tree_revision": state.snapshot.tree_revision,
                "snapshot_id": state.snapshot.snapshot_id,
                "driver_generation": state.snapshot.driver_generation,
            }
        target: dict = {}
        if action in ENTITY_ACTIONS:
            if rec is None:
                return {"action_id": action_id, "status": STATUS_REFUSED, "effect": "none", "reason": f"{action} needs an entity_id"}
            if rec.secure:
                return {"action_id": action_id, "status": STATUS_REFUSED, "effect": "none", "reason": "password-like controls cannot be read or acted on"}
            if rec.enabled is False:
                return {"action_id": action_id, "status": STATUS_REFUSED, "effect": "none", "reason": "the control is disabled"}
            ok, why = _check_action_capability(action, rec)
            if not ok:
                return {"action_id": action_id, "status": STATUS_REFUSED, "effect": "none", "reason": why}
            if not rec.element_token:
                return {"action_id": action_id, "status": STATUS_STALE, "effect": "none", "reason": "no current element token; observe first"}
            if not _allow_sensitive and sensitive_target(rec.name):
                return {
                    "action_id": action_id,
                    "status": STATUS_NEEDS_CONFIRMATION,
                    "effect": "none",
                    "reason": f"'{rec.name}' looks like an irreversible action and needs explicit confirmation",
                    "next": "ask_user",
                }
            target = {"element_token": rec.element_token, "row": rec.row, "entity_id": rec.entity_id}

        # Journal-ish audit hook before dispatch (the trusted caller owns the
        # real journal).
        record: dict[str, Any] = {
            "action_id": action_id,
            "task_id": ctx.task_id,
            "task_revision": ctx.task_revision,
            "window_id": model_id,
            "entity_id": rec.entity_id if rec is not None else None,
            "action": action,
            "args": _sanitize_args(action, args),
            "state_revision_before": state.state_revision if state is not None else None,
            "driver_generation": getattr(self.driver, "generation", None),
            "started_at": time.time(),
        }

        try:
            async with self.lease:
                result = await self.driver.invoke(
                    state.key if state is not None else None,
                    target,
                    action,
                    args,
                    preconditions=pre,
                    session=self.session_label,
                )
        except DesktopBusy as exc:
            return {"action_id": action_id, "status": STATUS_REFUSED, "effect": "none", "reason": str(exc)[:200]}
        except StaleState as exc:
            if model_id is not None:
                await self._refresh(model_id)
            latest = self.env.window(model_id).state_revision if model_id and model_id in self.env.windows else None
            return {
                "action_id": action_id,
                "status": STATUS_STALE,
                "effect": "none",
                "reason": str(exc)[:200],
                "state_revision": latest,
                "next": "observe",
            }
        except (InvalidArguments, Refused, DriverUnavailable) as exc:
            return {"action_id": action_id, "status": STATUS_REFUSED, "effect": "none", "reason": str(exc)[:200]}

        if not isinstance(result, dict):
            return {"action_id": action_id, "status": STATUS_UNKNOWN, "effect": "unconfirmed", "reason": "driver answered in an unknown shape"}
        if not result.get("ok"):
            status = result.get("status") if result.get("status") in (STATUS_REFUSED, STATUS_UNKNOWN) else STATUS_FAILED
            return {
                "action_id": action_id,
                "status": status,
                "effect": "none",
                "reason": str(result.get("reason") or "the driver refused the action")[:200],
            }

        # Publish the new state before verification: the read-back is the
        # evidence for both the caller and later actions.
        refresh: dict | None = None
        if model_id is not None and model_id in self.env.windows:
            refresh = await self._refresh(model_id)
            state = self.env.window(model_id)

        verification: dict | None = None
        if verify is not None and state is not None:
            verification = self._verify_spec(state, rec, verify)
            if verification["status"] == "satisfied":
                status = STATUS_VERIFIED
                effect = "confirmed"
            elif verification["status"] == "unsatisfied":
                status = STATUS_FAILED
                effect = "sent_not_verified"
            else:
                status = STATUS_UNKNOWN
                effect = "unconfirmed"
        else:
            status = STATUS_UNVERIFIED
            effect = "unconfirmed"

        record.update(
            {
                "status": status,
                "effect": effect,
                "verification": verification,
                "state_revision": state.state_revision if state is not None else None,
                "refresh_status": refresh.get("status") if isinstance(refresh, dict) else None,
            }
        )
        await self._emit_action(record)

        return {
            "action_id": action_id,
            "status": status,
            "effect": effect,
            "state_revision": state.state_revision if state is not None else None,
            "verification": verification,
            "state": self.env.project(window_id=model_id, task_id=ctx.task_id, task_revision=ctx.task_revision)
            if (state is not None and model_id is not None)
            else None,
            "next": "continue" if status == STATUS_VERIFIED else "observe",
        }

    def _verify_spec(self, state: WindowState, rec: EntityRecord | None, verify: Any) -> dict:
        """Evaluate the gateway's verify spec against the refreshed state.

        Two shapes are accepted: an element predicate list (Cua style) or a
        simple ``{"field": "value", "equals": "..."}`` on the acted entity."""
        if isinstance(verify, dict) and "field" in verify:
            field = str(verify.get("field") or "")
            target = rec
            if rec is not None and rec.entity_id in state.entities:
                target = state.entities[rec.entity_id]
            if target is None:
                target = next((r for r in state.entities.values() if r.entity_id == (rec.entity_id if rec else "")), None)
            if target is None:
                return {"status": "unknown", "source": "native_readback", "reason": "the acted entity is no longer in the window"}
            if field == "value":
                if "equals" in verify:
                    ok = target.value == verify.get("equals")
                elif "contains" in verify:
                    ok = isinstance(target.value, str) and str(verify.get("contains")) in target.value
                else:
                    return {"status": "unknown", "source": "native_readback", "reason": "verify field needs equals or contains"}
            else:
                have = getattr(target, field, None)
                ok = have == verify.get("equals")
            status = "satisfied" if ok else "unsatisfied"
            if not state.complete and not ok:
                status = "unknown"
            return {"status": status, "source": "native_readback", "field": field}
        expect = verify if isinstance(verify, list) else ([verify] if isinstance(verify, dict) else [])
        if not expect:
            return {"status": "unknown", "source": "native_readback", "reason": "unsupported verify spec"}
        result = self._eval_predicates(state, expect)
        return {
            "status": result["status"],
            "source": "native_readback",
            "predicates": result.get("predicates", []),
        }

    async def _emit_action(self, record: dict) -> None:
        if self.on_action is None:
            return
        try:
            out = self.on_action(record)
            if isinstance(out, Awaitable):
                await out
        except Exception:  # noqa: BLE001 - the audit sink must not break the action result
            pass

    # ------------------------------------------------------------ subscribe
    async def subscribe(
        self,
        ctx: TaskContext,
        *,
        entity_id: str,
        fields: list[str] | None = None,
        ttl_ms: int | None = None,
    ) -> dict:
        self._require(ctx)
        if not isinstance(entity_id, str) or not entity_id or len(entity_id) > 64:
            raise InvalidArguments("entity_id must be a short string")
        res = self.env.resolve_entity(entity_id)
        if res["status"] != "found":
            return {"status": res["status"], "reason": res.get("reason"), "entity_id": entity_id}
        if len(self._subscriptions) >= MAX_SUBSCRIPTIONS:
            return {"status": STATUS_REFUSED, "reason": "too many subscriptions"}
        try:
            ttl = int(ttl_ms if ttl_ms is not None else 60000)
        except (TypeError, ValueError):
            raise InvalidArguments("ttl_ms must be an integer") from None
        ttl = max(1000, min(ttl, 600000))
        sub_id = f"sub_{len(self._subscriptions) + 1:03d}"
        self._subscriptions[sub_id] = {
            "subscription_id": sub_id,
            "entity_id": entity_id,
            "window_id": res["window_id"],
            "fields": [str(f) for f in fields][:8] if isinstance(fields, list) else ["role", "name", "value"],
            "expires_at": time.monotonic() + ttl / 1000.0,
            "created_at": time.monotonic(),
        }
        return {"status": "ok", "subscription_id": sub_id, "entity_id": entity_id, "window_id": res["window_id"], "ttl_ms": ttl}

    def subscription_view(self) -> list[dict]:
        """Resolve current subscriptions against the live environment.

        Returns entries shaped like the Overlay follow protocol:
        ``{"subscription_id", "entity_id", "window_id", "status": "upsert"|"remove",
        "fields": {...}, "state_revision": ...}``.
        """
        now = time.monotonic()
        out: list[dict] = []
        expired: list[str] = []
        for sub_id, sub in self._subscriptions.items():
            if sub["expires_at"] <= now:
                expired.append(sub_id)
                continue
            res = self.env.resolve_entity(sub["entity_id"])
            if res["status"] == "found":
                rec: EntityRecord = res["record"]
                fields = {}
                for field in sub["fields"]:
                    if field == "value":
                        fields["value"] = None if rec.secure else rec.value
                    elif hasattr(rec, field):
                        fields[field] = getattr(rec, field)
                out.append(
                    {
                        "subscription_id": sub_id,
                        "entity_id": sub["entity_id"],
                        "window_id": res["window_id"],
                        "status": "upsert",
                        "fields": fields,
                        "state_revision": res["window"].state_revision,
                    }
                )
            else:
                out.append(
                    {
                        "subscription_id": sub_id,
                        "entity_id": sub["entity_id"],
                        "window_id": sub["window_id"],
                        "status": "remove",
                        "reason": res["status"],
                    }
                )
        for sub_id in expired:
            self._subscriptions.pop(sub_id, None)
        return out

    # ---------------------------------------------------------------- batch
    async def batch(
        self,
        ctx: TaskContext,
        *,
        actions: list[dict],
        stop_on_failure: bool = True,
    ) -> dict:
        self._require(ctx)
        if not self.allow_batch:
            return {"status": STATUS_REFUSED, "reason": "batch actions are disabled"}
        if not isinstance(actions, list) or not actions:
            raise InvalidArguments("actions must be a non-empty list")
        if len(actions) > MAX_BATCH_ACTIONS:
            raise InvalidArguments(f"at most {MAX_BATCH_ACTIONS} actions per batch")
        normalized: list[dict] = []
        for item in actions:
            if not isinstance(item, dict):
                raise InvalidArguments("every batch item must be an object")
            action = item.get("action")
            if not isinstance(action, str) or action not in ACTIONS:
                raise InvalidArguments(f"batch item action must be one of {', '.join(ACTIONS)}")
            entity_id = item.get("entity_id") or item.get("target")
            if entity_id is not None and (not isinstance(entity_id, str) or len(entity_id) > 64):
                raise InvalidArguments("batch item entity_id must be a short string")
            args = item.get("args") or {}
            if not isinstance(args, dict):
                raise InvalidArguments("batch item args must be an object")
            step_id = item.get("id") if isinstance(item.get("id"), str) and item.get("id").strip() else f"s{len(normalized) + 1}"
            normalized.append(
                {
                    "id": step_id.strip()[:32],
                    "entity_id": entity_id,
                    "window_id": item.get("window_id"),
                    "action": action,
                    "args": args,
                    "expected_state_revision": item.get("expected_state_revision"),
                    "verify": item.get("expect") if item.get("expect") is not None else item.get("verify"),
                    "requires": item.get("requires"),
                }
            )
        completed: list[str] = []
        verified: list[str] = []
        results: list[dict] = []
        reason: str | None = None
        stopped = False
        last_window: str | None = None
        for index, step in enumerate(normalized):
            # Precondition predicates are evaluated on the live state.
            if step["requires"] is not None:
                req = step["requires"] if isinstance(step["requires"], list) else [step["requires"]]
                target = step["window_id"]
                if target is None and step["entity_id"]:
                    res = self.env.resolve_entity(step["entity_id"])
                    target = res.get("window_id")
                if target is None:
                    target = self.env.active_window
                if target is not None and target in self.env.windows:
                    state = self.env.window(target)
                    pre = self._eval_predicates(state, req)
                    if pre["status"] != "satisfied":
                        stopped = True
                        reason = f"step {step['id']} requires not satisfied ({step['action']})"
                        results.append({"id": step["id"], "status": pre["status"] if pre["status"] != "satisfied" else "unknown", "stage": "requires"})
                        break
            try:
                out = await self.act(
                    ctx,
                    action=step["action"],
                    entity_id=step["entity_id"],
                    window_id=step["window_id"],
                    args=step["args"],
                    expected_state_revision=step["expected_state_revision"],
                    verify=step["verify"],
                    _allow_sensitive=False,
                )
            except InvalidArguments:
                raise
            except Refused as exc:
                out = {"status": STATUS_REFUSED, "reason": str(exc)[:200], "effect": "none"}
            results.append({"id": step["id"], **out})
            if out.get("status") == STATUS_VERIFIED:
                completed.append(step["id"])
                verified.append(step["id"])
            elif out.get("status") == STATUS_UNVERIFIED:
                completed.append(step["id"])
            if out.get("state") and isinstance(out["state"].get("task_view"), dict):
                last_window = out["state"]["task_view"].get("window_id") or last_window
            if out.get("status") != STATUS_VERIFIED:
                stopped = True
                reason = reason or f"step {step['id']} stopped with status {out.get('status')}"
                if stop_on_failure:
                    break
        pending = [s["id"] for s in normalized if s["id"] not in completed]
        latest = None
        if last_window is not None and last_window in self.env.windows:
            latest = self.env.project(window_id=last_window, task_id=ctx.task_id, task_revision=ctx.task_revision)
        return {
            "status": "completed" if not stopped or (not stop_on_failure and not pending) else "stopped",
            "completed_steps": completed,
            "verified_steps": verified,
            "pending_steps": pending,
            "reason": reason,
            "results": results,
            "latest_state": latest,
        }


__all__ = [
    "ComputerUseGateway",
    "MAX_BATCH_ACTIONS",
    "MAX_SUBSCRIPTIONS",
    "TaskContext",
]
