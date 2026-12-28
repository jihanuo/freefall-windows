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
import hashlib
import itertools
import json
import secrets
import time
import uuid
from contextlib import asynccontextmanager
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
from .presentation import PresentationHub, sanitize_label
from .refresh import RefreshCoordinator
from .resources import (
    PHYSICAL_INPUT,
    WRITE,
    ResourceRequest,
    ResourceScheduler,
    ResourceTimeout,
    derive_action_resources,
    resource_key,
)

MAX_BATCH_ACTIONS = 8
MAX_SUBSCRIPTIONS = 32
DEFAULT_REFRESH_AGE_S = 2.0
DEFAULT_WAIT_MS = 5000
MAX_WAIT_MS = 10000
VERIFY_POLL_S = 0.15
CONFIRMATION_TIMEOUT_S = 60.0

# Launching an interpreter, shell or system tool from a model action is never
# an ordinary task step; these are refused at the gateway (not only the
# prompt). Legitimate apps (Notepad, Calculator, Explorer, the managed
# browser) stay allowed.
BLOCKED_LAUNCH_STEMS = frozenset(
    {
        "cmd", "command", "powershell", "pwsh", "wsl", "bash", "sh", "wt", "windowsterminal",
        "regedit", "regedt32", "taskmgr", "msiexec", "schtasks", "sc", "net", "netsh",
        "certutil", "bitsadmin", "rundll32", "regsvr32", "wscript", "cscript", "mshta", "mmc",
    }
)
BLOCKED_LAUNCH_EXTS = (".bat", ".cmd", ".ps1", ".vbs", ".js", ".hta", ".scr", ".msi", ".reg")


@dataclass(frozen=True)
class TaskContext:
    """Trusted per-call context. Never built from model arguments."""

    task_id: str
    task_revision: int
    origin: str | None = None
    attempt_id: str | None = None
    scope_generation: int | None = None
    # Computed from the trusted task's title/revision, never a model option.
    commit_intent: bool = False


@dataclass(frozen=True)
class PendingConfirmation:
    """One-time approval bound to a concrete action attempt and target.

    The token never enters the journal, the model-visible schema or a log.
    The digest covers the trusted task/attempt context, the action and its
    arguments, the resolved target identity, the target state revision and
    the verify spec, so an approval for one target cannot be replayed for a
    different action, task revision, window or changed tree.
    """

    token: str
    summary: str
    digest: str
    task_id: str
    task_revision: int
    attempt_id: str | None
    scope_generation: int | None
    origin: str | None
    action_id: str
    action: str
    entity_id: str | None
    window_id: str | None
    window_key: str | None
    state_revision: int | None
    expires_at: float


def _confirmation_digest(
    ctx: TaskContext,
    *,
    action: str,
    entity_id: str | None,
    window_id: str | None,
    window_key: str | None,
    state_revision: int | None,
    args: dict,
    expected_state_revision: int | None,
    verify: Any,
) -> str:
    payload = {
        "task_id": ctx.task_id,
        "task_revision": ctx.task_revision,
        "origin": ctx.origin,
        "attempt_id": ctx.attempt_id,
        "scope_generation": ctx.scope_generation,
        "action": action,
        "entity_id": entity_id,
        "window_id": window_id,
        "window_key": window_key,
        "state_revision": state_revision,
        "expected_state_revision": expected_state_revision,
        "args": args,
        "verify": verify,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _sensitive_window_action(action: str, args: dict) -> tuple[str, str] | None:
    """Policy for window-level actions (launch / system shortcuts)."""
    if action == "launch":
        raw = args.get("path") or args.get("name") or ""
        value = str(raw).strip().strip('"')
        base = value.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        stem = base[:-4] if base.endswith(".exe") else base
        stem = stem.split(".", 1)[0]
        if stem in BLOCKED_LAUNCH_STEMS or value.casefold().endswith(BLOCKED_LAUNCH_EXTS):
            return (
                STATUS_REFUSED,
                "launching shells, scripts, installers or system tools is blocked by policy",
            )
        return None
    keys: list[str] = []
    if action == "hotkey":
        raw_keys = args.get("keys")
        if isinstance(raw_keys, list):
            keys = [str(k).strip().casefold() for k in raw_keys if str(k).strip()]
    elif action == "press_key":
        key = str(args.get("key") or "").strip().casefold()
        if key:
            keys.append(key)
        mods = args.get("modifiers")
        if isinstance(mods, list):
            keys.extend(str(m).strip().casefold() for m in mods if str(m).strip())
    if not keys:
        return None
    keyset = set(keys)
    label = "+".join(keys)
    if ("shift" in keyset and keyset & {"delete", "del"}) or (
        keyset & {"ctrl", "control", "cmd", "command"} and keyset & {"enter", "return"}
    ):
        return STATUS_NEEDS_CONFIRMATION, "this shortcut can submit or permanently delete content"
    if keyset & {"win", "windows", "meta", "super", "cmd", "command"}:
        return STATUS_NEEDS_CONFIRMATION, f"system shortcut '{label}' needs explicit confirmation"
    if {"alt", "f4"} <= keyset:
        return STATUS_NEEDS_CONFIRMATION, f"closing a window with '{label}' needs explicit confirmation"
    if {"ctrl", "shift", "esc"} <= keyset or {"ctrl", "alt", "del"} <= keyset or {"ctrl", "shift", "delete"} <= keyset:
        return STATUS_NEEDS_CONFIRMATION, f"system shortcut '{label}' needs explicit confirmation"
    return None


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
        authorize_write: Callable[[TaskContext], bool] | None = None,
        on_prepare: Callable[[dict], Any] | None = None,
        on_presentation: Callable[[dict], Any] | None = None,
        presentation: PresentationHub | None = None,
        request_confirmation: Callable[[dict], Any] | None = None,
        confirmation_timeout_s: float = CONFIRMATION_TIMEOUT_S,
        office_adapters: dict[str, Any] | None = None,
        office_factory: Callable[[str], Any] | None = None,
        context: Any = None,
        visual: Any = None,
        visual_authorized: bool = False,
        scheduler: ResourceScheduler | None = None,
        parallel_scheduling: bool = False,
        scheduler_timeout_s: float = 8.0,
        cross_process_resources: bool = False,
    ):
        self.driver = driver
        self.env = environment or DesktopRegistry(driver_generation=getattr(driver, "generation", None))
        # Fail closed: without an authorize callback nothing is allowed.
        self.authorize = authorize or (lambda _task_id, _revision: False)
        # Write-only permission (task phase / attempt / mode / owner gates).
        # When absent the read callback is the only authorization.
        self.authorize_write = authorize_write
        self.window_allowed = window_allowed or (lambda info: True)
        self.on_action = on_action
        # Write-ahead journal boundary: called inside the machine lease and
        # target lock, after every precondition, immediately before dispatch.
        # An exception here forbids dispatch (journal failure => no write).
        self.on_prepare = on_prepare
        self.on_presentation = on_presentation
        self.presentation = presentation or PresentationHub(scope_generation=0)
        self.coordinator: RefreshCoordinator | None = None
        self.session_label = session_label
        self.max_elements = int(max_elements)
        self.allow_batch = bool(allow_batch)
        # Machine-session-wide input lease: two brands must not inject at once.
        self.lease = lease or MachineWriteLease()
        self._locks: dict[str, asyncio.Lock] = {}
        self._allowed_keys: set[str] = set()
        self._action_seq = itertools.count(1)
        self._subscriptions: dict[str, dict] = {}
        # One-time confirmation requests (sensitive actions); never exposed to
        # the model. The trusted callback asks the user through the owner UI;
        # without one, sensitive actions keep returning needs_confirmation.
        self.request_confirmation = request_confirmation
        self.confirmation_timeout_s = max(1.0, float(confirmation_timeout_s))
        self._confirmations: dict[str, PendingConfirmation] = {}
        self._confirm_cancels: dict[str, asyncio.Event] = {}
        self._typed_tasks: set[str] = set()
        self._unresolved_commits: set[str] = set()
        self._stopped_reason: str | None = None
        self._started = False
        self._closed = False
        self._dispatch_fence_checks = 0
        self._dispatch_fence_refusals = 0
        # V3 Phase 1: Excel/Word COM adapters for the closed office tool
        # surface. Created lazily on first use (never starts a user's Office
        # app: the defaults attach to an already-running instance only).
        self.office_adapters: dict[str, Any] = dict(office_adapters or {})
        self.office_factory = office_factory
        # Optional ContextProjection: a successful office read projects the
        # document/selection so deictic references ("this formula") resolve.
        self.context = context
        # V3 Phase 1 WB-C visual fallback. Default off: captures only after
        # the trusted caller explicitly enables visual authorization, and
        # every click still goes through the normal write gate/journal/fence.
        self.visual = visual
        self.visual_authorized = bool(visual_authorized)
        # V3 WP-D: per-resource write leases + physical-input exclusivity.
        # Default scheduling keeps the global machine write lease around every
        # write (same behavior as before) while recording/acquiring the
        # derived resource lease too. ``parallel_scheduling`` is opt-in: it
        # limits the machine lease to physical-input actions so independent
        # non-physical tasks can overlap on distinct resources.
        # ``cross_process_resources`` opts into per-resource OS named mutexes
        # for write leases (see ResourceScheduler). Off by default so existing
        # serialized behavior is unchanged; when a scheduler is injected its
        # own ``cross_process`` setting applies unless this flag is enabled.
        self.cross_process_resources = bool(cross_process_resources)
        self.scheduler = (
            scheduler if scheduler is not None
            else ResourceScheduler(cross_process=self.cross_process_resources)
        )
        self.parallel_scheduling = bool(parallel_scheduling)
        self.scheduler_timeout_s = max(0.0, float(scheduler_timeout_s))

    # ---------------------------------------------------------------- life
    async def start(self) -> None:
        if self._started:
            return
        await self.driver.start()
        generation = getattr(self.driver, "generation", None)
        self.env.driver_generation = generation
        self._started = True

    def start_refresh(self, *, interval_s: float | None = None) -> RefreshCoordinator:
        """Start the background subscription refresh coordinator (idle until
        a subscription exists)."""
        if self.coordinator is None:
            self.coordinator = RefreshCoordinator(
                self, interval_s=interval_s if interval_s is not None else 0.5
            )
            self.coordinator.start()
        return self.coordinator

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.cancel_all_confirmations()
        if self.coordinator is not None:
            try:
                await self.coordinator.close()
            except Exception:  # noqa: BLE001
                pass
            self.coordinator = None
        for adapter in list(self.office_adapters.values()):
            close = getattr(adapter, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 - Office adapters never quit user apps
                    pass
        self.office_adapters.clear()
        try:
            await self.driver.close()
        except Exception:  # noqa: BLE001 - closing is best effort
            pass

    @property
    def capabilities(self) -> dict:
        caps = getattr(self.driver, "capabilities", None)
        out = {
            "structured": bool(getattr(caps, "structured", True)),
            "background": bool(getattr(caps, "background", False)),
            "verification": str(getattr(caps, "verification", "none")),
            "screenshots": bool(getattr(caps, "screenshots", False)),
            "browser": bool(getattr(caps, "browser", False)),
            "launch": bool(getattr(caps, "launch", False)),
            "backend": str(getattr(caps, "backend", "unknown")),
            "driver_generation": getattr(self.driver, "generation", None),
            "batch": bool(self.allow_batch),
            "continuous_refresh": self.coordinator is not None,
            "presentation_events": True,
        }
        policy = getattr(self.driver, "browser_policy", None)
        describe = getattr(policy, "describe", None)
        if callable(describe):
            try:
                out["browser_policy"] = describe()
            except Exception:  # noqa: BLE001 - diagnostics only
                pass
        visual_desc: dict = {"authorized": bool(self.visual_authorized), "available": False}
        if self.visual is not None:
            vd = getattr(self.visual, "describe", None)
            if callable(vd):
                try:
                    info = vd()
                    if isinstance(info, dict):
                        visual_desc.update(info)
                except Exception:  # noqa: BLE001 - diagnostics only
                    pass
            else:
                av = getattr(self.visual, "available", None)
                visual_desc["available"] = bool(av()) if callable(av) else False
        out["visual_fallback"] = visual_desc
        out["resource_scheduler"] = {
            "enabled": self.scheduler is not None,
            "parallel_scheduling": bool(self.parallel_scheduling),
            "cross_process": bool(
                self.cross_process_resources
                or getattr(self.scheduler, "cross_process", False)
            ),
            "timeout_s": self.scheduler_timeout_s,
        }
        return out

    def set_scope_generation(self, generation: int) -> None:
        if self.env.set_scope_generation(generation):
            self._allowed_keys.clear()
            self._subscriptions.clear()
            self.cancel_all_confirmations()
            try:
                self.presentation.reset_scope("scope generation changed")
            except Exception:  # noqa: BLE001
                pass
            if self.coordinator is not None:
                self.coordinator.wake()

    def revoke(self, reason: str = "authorization revoked") -> None:
        self.env.revoke(reason)
        self._allowed_keys.clear()
        self._subscriptions.clear()
        self.cancel_all_confirmations()
        try:
            self.presentation.annotation_clear(reason="authorization revoked")
            self.presentation.reset_scope(reason[:64])
        except Exception:  # noqa: BLE001
            pass
        if self.coordinator is not None:
            self.coordinator.wake()

    def _require(self, ctx: TaskContext, *, write: bool = False) -> None:
        if self._stopped_reason is not None:
            raise Refused(f"the runtime was stopped: {self._stopped_reason}")
        if not isinstance(ctx, TaskContext) or not isinstance(ctx.task_id, str) or not ctx.task_id:
            raise Refused("no task binding for this call")
        if isinstance(ctx.task_revision, bool) or not isinstance(ctx.task_revision, int):
            raise Refused("invalid task revision")
        if ctx.scope_generation is not None:
            if isinstance(ctx.scope_generation, bool) or int(ctx.scope_generation) != int(self.env.scope_generation):
                raise Refused("the scope generation changed")
        try:
            allowed = self.authorize(ctx.task_id, ctx.task_revision)
        except Exception:  # noqa: BLE001 - an authorization error is a refusal
            allowed = False
        if not allowed:
            raise Refused("not authorized for this task revision")
        if write and self.authorize_write is not None:
            try:
                allowed_write = bool(self.authorize_write(ctx))
            except Exception:  # noqa: BLE001 - a failing write gate refuses
                allowed_write = False
            if not allowed_write:
                raise Refused("this task attempt is not allowed to write")
        if not self._started or self._closed:
            raise DriverUnavailable("the computer-use gateway is not available")

    def dispatch_allowed(self, ctx: TaskContext) -> bool:
        """Final admission fence used by callers/tests before invoking."""
        try:
            self._require(ctx, write=True)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _lock(self, model_id: str) -> asyncio.Lock:
        lock = self._locks.get(model_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[model_id] = lock
        return lock

    @asynccontextmanager
    async def _action_guard(self, task_id: str, requests: list[ResourceRequest], *, physical: bool):
        """Acquire derived resource lease(s), then the machine input lease.

        The scheduler lease is always acquired around the dispatch (write
        mutex on the derived window/document/office/browser keys, plus the
        global physical-input key for input-injecting actions). By default the
        global machine write lease is also held (previous behavior); with
        ``parallel_scheduling`` it is required only for physical-input actions
        so independent non-physical resources may proceed concurrently.

        When ``cross_process_resources`` is enabled (or the injected scheduler
        has ``cross_process=True``), write keys also take a non-blocking OS
        named mutex per canonical key; a contended key times out into
        ``ResourceTimeout``/``resource_busy`` while disjoint keys proceed.
        """
        lease = None
        if self.scheduler is not None:
            process_wide = True if self.cross_process_resources else None
            lease = await self.scheduler.acquire(
                task_id, requests, timeout_s=self.scheduler_timeout_s,
                process_wide=process_wide,
            )
        try:
            needs_machine = (not self.parallel_scheduling) or bool(physical)
            if needs_machine:
                async with self.lease:
                    yield
            else:
                yield
        finally:
            if lease is not None:
                lease.release()

    @staticmethod
    def _resources_for_action(action: str, state: WindowState | None, model_id: str | None) -> tuple[list[ResourceRequest], bool]:
        """Derive resources from the actual target (never model hints)."""
        reqs = derive_action_resources(
            action,
            window_id=model_id,
            app=(state.app_name if state is not None else None),
            physical=True,
        )
        physical = any(r.key == PHYSICAL_INPUT and r.mode == WRITE for r in reqs)
        return reqs, physical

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

    async def _refresh_locked(self, model_id: str) -> dict:
        """One driver observation while the caller already holds the window lock."""
        state = self.env.window(model_id)
        if not self._allowed(state.key):
            raise Refused("this window is outside the authorized scope")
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
        result = self.env.observe(model_id, obs)
        self._sync_follow(model_id)
        return result

    async def _refresh(self, model_id: str, *, query: str | None = None) -> dict:
        state = self.env.window(model_id)
        if not self._allowed(state.key):
            raise Refused("this window is outside the authorized scope")
        async with self._lock(model_id):
            return await self._refresh_locked(model_id)

    def _sync_follow(self, model_id: str) -> None:
        """Refresh follow annotations from the current registry state."""
        try:
            state = self.env.window(model_id)
            active_ids = {
                a.get("entity_id")
                for a in self.presentation.active_annotations()
                if a.get("follow") and a.get("window_id") == model_id
            }
            for entity_id in active_ids:
                if not entity_id:
                    continue
                res = self.env.resolve_entity(entity_id)
                if res.get("status") == "found" and state.status == FRESH:
                    rec = res["record"]
                    self.presentation.sync_entity(
                        entity_id,
                        rect_frame=rec.frame,
                        window_id=model_id,
                        state_revision=state.state_revision,
                        present=True,
                    )
                else:
                    self.presentation.sync_entity(
                        entity_id, rect_frame=None, window_id=model_id,
                        state_revision=None, present=False,
                    )
        except Exception:  # noqa: BLE001 - follow updates never break a read
            pass

    def _prune_subscriptions(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for sub_id in [sid for sid, sub in self._subscriptions.items() if sub.get("expires_at", 0) <= now]:
            self._subscriptions.pop(sub_id, None)

    def clear_task(self, task_id: str) -> None:
        """Task ended/cancelled: drop its subscriptions and annotations."""
        self._subscriptions = {
            sid: sub for sid, sub in self._subscriptions.items()
            if sub.get("task_id") != task_id
        }
        self.cancel_task_confirmations(task_id)
        self._typed_tasks.discard(task_id)
        self._unresolved_commits.discard(task_id)
        try:
            self.presentation.drop_task(task_id)
        except Exception:  # noqa: BLE001
            pass
        if self.coordinator is not None:
            self.coordinator.wake()

    def cancel_task_confirmations(self, task_id: str) -> None:
        """Withdraw pending confirmations of one task without consuming them."""
        event = self._confirm_cancels.pop(task_id, None)
        if event is not None:
            event.set()
        for token, pending in list(self._confirmations.items()):
            if pending.task_id == task_id:
                self._confirmations.pop(token, None)

    def cancel_all_confirmations(self) -> None:
        for event in list(self._confirm_cancels.values()):
            event.set()
        self._confirm_cancels.clear()
        self._confirmations.clear()

    def emergency_stop(self, reason: str = "stopped") -> None:
        """Trusted Stop/Esc path: freeze all new dispatch at once.

        In-flight driver calls cannot be recalled; they still record their
        honest outcome. No new confirmation or action is admitted afterwards.
        """
        if self._stopped_reason is None:
            self._stopped_reason = str(reason or "stopped")[:120]
        self.cancel_all_confirmations()

    def mark_windows_dirty(self, pid: int | None = None, *, window_ids: list[str] | None = None) -> int:
        """A platform dirty hint (WinEvent): mark subscribed windows dirty.

        Only already-subscribed windows are touched; the hint carries no
        element text or user data. Returns how many windows were marked.
        """
        coordinator = self.coordinator
        if coordinator is None:
            return 0
        marked = 0
        now = time.monotonic()
        for sub in list(self._subscriptions.values()):
            if float(sub.get("expires_at", 0.0)) <= now:
                continue
            wid = sub.get("window_id")
            if not isinstance(wid, str) or wid not in self.env.windows:
                continue
            state = self.env.window(wid)
            if window_ids is not None and wid not in window_ids:
                continue
            if pid is not None and state.key.pid != pid:
                continue
            coordinator.mark_dirty(wid)
            marked += 1
        return marked

    def _confirmation_summary(self, action: str, rec: EntityRecord | None, state: WindowState | None) -> str:
        if rec is not None:
            target = sanitize_label(rec.name or rec.role or "control", 60)
            app = sanitize_label((state.app_name if state is not None else "") or "the target window", 40)
            return sanitize_label(
                f'Allow one action: {action} "{target}" in {app}. Only this exact target; nothing else runs.',
                180,
            )
        if action == "launch":
            return "Allow Aivela to start an application? Only the exact launch you asked for."
        return sanitize_label(f"Allow one system action ({action})? It affects the active window.", 180)

    async def _ask_confirmation(self, request: dict) -> bool:
        callback = self.request_confirmation
        if callback is None:
            return False
        try:
            answer = callback(request)
            if isinstance(answer, Awaitable):
                answer = await answer
            return answer is True
        except Exception:  # noqa: BLE001 - a failed prompt never approves
            return False

    async def _request_confirmation(
        self,
        ctx: TaskContext,
        *,
        action_id: str,
        action: str,
        rec: EntityRecord | None,
        state: WindowState | None,
        model_id: str | None,
        args: dict,
        expected_state_revision: int | None,
        verify: Any,
        why: str,
        summary: str | None = None,
    ) -> tuple[str | None, str | None]:
        """Ask the owner UI for one action; never holds the machine lease."""
        # One task has one trusted confirmation surface. A second request
        # must not replace the cancellation event of an existing prompt.
        if ctx.task_id in self._confirm_cancels:
            return None, "another confirmation is pending"
        if not self.dispatch_allowed(ctx):
            return None, "the task changed before confirmation"
        summary = summary or self._confirmation_summary(action, rec, state)
        if ctx.task_id in self._unresolved_commits:
            summary = "An earlier action is not verified. Check for duplicate effects. " + summary
        elif "may submit" in why and "may submit" not in summary:
            summary = "This may submit, send or pay. " + summary
        token = f"cfl_{secrets.token_hex(12)}"
        now = time.monotonic()
        timeout = self.confirmation_timeout_s
        window_key = state.key.key() if state is not None else None
        state_revision = state.state_revision if state is not None else None
        digest = _confirmation_digest(
            ctx,
            action=action,
            entity_id=rec.entity_id if rec is not None else None,
            window_id=model_id,
            window_key=window_key,
            state_revision=state_revision,
            args=args,
            expected_state_revision=expected_state_revision,
            verify=verify,
        )
        self._confirmations[token] = PendingConfirmation(
            token=token,
            summary=summary,
            digest=digest,
            task_id=ctx.task_id,
            task_revision=int(ctx.task_revision),
            attempt_id=ctx.attempt_id,
            scope_generation=ctx.scope_generation,
            origin=ctx.origin,
            action_id=action_id,
            action=action,
            entity_id=rec.entity_id if rec is not None else None,
            window_id=model_id,
            window_key=window_key,
            state_revision=state_revision,
            expires_at=now + timeout,
        )
        cancel = asyncio.Event()
        self._confirm_cancels[ctx.task_id] = cancel
        try:
            event = self.presentation.needs_confirmation(
                task_id=ctx.task_id,
                task_revision=ctx.task_revision,
                action_id=action_id,
                label=summary or why,
            )
            await self._publish_presentation(event)
        except Exception:  # noqa: BLE001 - the confirmation card is the authority, not the overlay
            pass
        if cancel.is_set() or not self.dispatch_allowed(ctx):
            self._confirmations.pop(token, None)
            if self._confirm_cancels.get(ctx.task_id) is cancel:
                self._confirm_cancels.pop(ctx.task_id, None)
            return None, "the task changed before confirmation"
        request = {
            "confirmation_id": token,
            "task_id": ctx.task_id,
            "task_revision": int(ctx.task_revision),
            "attempt_id": ctx.attempt_id,
            "scope_generation": ctx.scope_generation,
            "action_id": action_id,
            "action": action,
            "entity_id": rec.entity_id if rec is not None else None,
            "window_id": model_id,
            "summary": summary,
            "timeout_s": timeout,
        }
        ask = asyncio.create_task(self._ask_confirmation(request), name=f"aivela-confirm-{action_id}")
        waiter = asyncio.create_task(cancel.wait(), name=f"aivela-confirm-cancel-{action_id}")
        approved = False
        reason: str | None = None
        try:
            done, _ = await asyncio.wait({ask, waiter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if cancel.is_set():
                reason = "the task changed while waiting for confirmation"
            elif ask not in done:
                reason = "the confirmation timed out"
            else:
                try:
                    approved = (await ask) is True
                except Exception:  # noqa: BLE001
                    approved = False
                if not approved:
                    reason = "the action was declined in the confirmation card"
        finally:
            for task in (ask, waiter):
                if not task.done():
                    task.cancel()
            await asyncio.gather(ask, waiter, return_exceptions=True)
            if self._confirm_cancels.get(ctx.task_id) is cancel:
                self._confirm_cancels.pop(ctx.task_id, None)
            if not approved:
                self._confirmations.pop(token, None)
        return (token if approved else None), reason

    def _consume_confirmation(
        self,
        token: str,
        ctx: TaskContext,
        *,
        action: str,
        rec: EntityRecord | None,
        state: WindowState | None,
        model_id: str | None,
        args: dict,
        expected_state_revision: int | None,
        verify: Any,
    ) -> bool:
        """Validate a one-time approval against the fresh target and consume it."""
        pending = self._confirmations.get(token)
        if pending is None:
            return False
        window_key = state.key.key() if state is not None else None
        state_revision = state.state_revision if state is not None else None
        digest = _confirmation_digest(
            ctx,
            action=action,
            entity_id=rec.entity_id if rec is not None else None,
            window_id=model_id,
            window_key=window_key,
            state_revision=state_revision,
            args=args,
            expected_state_revision=expected_state_revision,
            verify=verify,
        )
        ok = (
            pending.expires_at > time.monotonic()
            and pending.digest == digest
            and pending.task_id == ctx.task_id
            and pending.task_revision == int(ctx.task_revision)
            and pending.attempt_id == ctx.attempt_id
            and pending.scope_generation == ctx.scope_generation
            and pending.origin == ctx.origin
            and pending.action == action
            and pending.entity_id == (rec.entity_id if rec is not None else None)
            and pending.window_key == window_key
            and pending.state_revision == state_revision
        )
        self._confirmations.pop(token, None)
        return ok

    async def browser_open(self, ctx: TaskContext, *, url: str) -> dict:
        """Open a loopback test page in the managed, isolated browser.

        Navigation is a trusted write action: it goes through the same task
        binding, write gate, machine lease, write-ahead journal, presentation
        events and scope filter as every other act. Only the managed temporary
        profile is used; user browsers/profiles are never attached.
        """
        self._require(ctx, write=True)
        from .drivers.browser import validate_loopback_url

        opener = getattr(self.driver, "browser_open", None)
        validator = getattr(self.driver, "validate_browser_url", None)
        target = validator(url) if callable(validator) else validate_loopback_url(url)
        if not callable(opener):
            raise InvalidArguments("the managed browser adapter is not available in this runtime")
        action_id = f"act_{next(self._action_seq):03d}_{uuid.uuid4().hex[:6]}"
        record: dict[str, Any] = {
            "action_id": action_id,
            "task_id": ctx.task_id,
            "task_revision": ctx.task_revision,
            "attempt_id": ctx.attempt_id,
            "scope_generation": ctx.scope_generation,
            "window_id": None,
            "entity_id": None,
            "action": "browser_open",
            "args": {"action": "browser_open", "url": target[:200]},
            "state_revision_before": None,
            "driver_generation": getattr(self.driver, "generation", None),
            "started_at": time.time(),
        }
        resource_reqs = [ResourceRequest(resource_key("browser", "managed"), WRITE)]
        try:
            async with self._action_guard(ctx.task_id, resource_reqs, physical=False):
                self._require(ctx, write=True)
                if self.on_prepare is not None:
                    try:
                        prepared = self.on_prepare(record)
                        if isinstance(prepared, Awaitable):
                            await prepared
                    except Exception as exc:  # noqa: BLE001 - journal failure forbids the write
                        return self._refusal(
                            action_id, STATUS_REFUSED, f"journal unavailable: {exc}"[:200], next="do_not_retry"
                        )
                await self._present_action_started(record, None, None)
                try:
                    # An emergency stop can arrive during the journal or UI
                    # callback. The browser must obey the same final fence.
                    self._dispatch_fence_checks += 1
                    try:
                        self._require(ctx, write=True)
                    except Refused:
                        self._dispatch_fence_refusals += 1
                        raise
                    result = opener(target)
                    if isinstance(result, Awaitable):
                        result = await result
                except asyncio.CancelledError:
                    await self._finish_unknown(ctx, record, None, None, "cancelled after browser dispatch")
                    raise
                except (InvalidArguments, Refused) as exc:
                    record.update({"status": STATUS_REFUSED, "effect": "none", "reason": str(exc)[:200]})
                    await self._emit_action(record)
                    await self._present_action_result(record, None, None)
                    return self._envelope(record, None, None, ctx)
                except Exception as exc:  # noqa: BLE001 - navigation may or may not have happened
                    record.update({
                        "status": STATUS_UNKNOWN,
                        "effect": "unconfirmed",
                        "reason": f"{type(exc).__name__}: {exc}"[:200],
                    })
                    await self._emit_action(record)
                    await self._present_action_result(record, None, None)
                    return self._envelope(record, None, None, ctx)
                if not isinstance(result, dict) or not result.get("ok"):
                    reason = str((result or {}).get("reason") if isinstance(result, dict) else "browser open failed")[:200]
                    record.update({"status": STATUS_REFUSED, "effect": "none", "reason": reason})
                    await self._emit_action(record)
                    await self._present_action_result(record, None, None)
                    return self._envelope(record, None, None, ctx)
                # The new browser window must pass the same trusted window
                # filter as native windows; if the scope forbids it, the open
                # is refused rather than silently granting access.
                await self._refresh_index()
                model_id = next(
                    (wid for wid, st in self.env.windows.items() if getattr(st.key, "platform", "") == "browser"),
                    None,
                )
                if model_id is None or not self._allowed(self.env.window(model_id).key):
                    record.update({
                        "status": STATUS_REFUSED,
                        "effect": "none",
                        "reason": "the managed browser window is outside the authorized scope",
                    })
                    await self._emit_action(record)
                    await self._present_action_result(record, None, None)
                    return self._envelope(record, None, None, ctx)
                lock = self._lock(model_id)
                await lock.acquire()
                try:
                    refresh = await self._refresh_locked(model_id)
                finally:
                    lock.release()
                state = self.env.window(model_id)
                fresh = state.status == FRESH and isinstance(refresh, dict) and refresh.get("status") in ("changed", "unchanged")
                record.update({
                    "status": STATUS_VERIFIED if fresh else STATUS_UNVERIFIED,
                    "effect": "confirmed" if fresh else "unconfirmed",
                    "window_id": model_id,
                    "state_revision": state.state_revision,
                    "refresh_status": refresh.get("status") if isinstance(refresh, dict) else None,
                    "verification": {
                        "status": "satisfied" if fresh else "unknown",
                        "source": "browser_dom",
                        "url": str(result.get("url") or target)[:200],
                        "title": str(result.get("title") or "")[:120],
                    },
                })
                await self._emit_action(record)
                await self._present_action_result(record, state, None)
                return self._envelope(record, state, model_id, ctx)
        except DesktopBusy as exc:
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])
        except ResourceTimeout as exc:
            return self._refusal(action_id, STATUS_REFUSED, f"resources busy: {str(exc)[:160]}",
                                 error_kind="resource_busy", next="observe")
        except Refused as exc:
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])

    # ------------------------------------------------------------- office
    def _office_adapter(self, app: str) -> Any:
        """Lazily resolve the Excel/Word COM adapter for one closed app key."""
        adapter = self.office_adapters.get(app)
        if adapter is not None:
            return adapter
        if self.office_factory is not None:
            adapter = self.office_factory(app)
        else:
            from .drivers.office import ExcelComAdapter, WordComAdapter

            adapter = ExcelComAdapter() if app == "excel" else WordComAdapter()
        self.office_adapters[app] = adapter
        return adapter

    @staticmethod
    def _office_has_method(adapter: Any, op: str) -> bool:
        return callable(getattr(adapter, "a" + op, None)) or callable(getattr(adapter, op, None))

    @staticmethod
    def _office_invoke(adapter: Any, op: str, kwargs: dict) -> Any:
        """Prefer the adapter's async wrapper; otherwise run its synchronous
        method on a worker thread so COM blocking never stalls the event loop."""
        async_method = getattr(adapter, "a" + op, None)
        if callable(async_method):
            return async_method(**kwargs)
        sync_method = getattr(adapter, op, None)
        if callable(sync_method):
            return asyncio.to_thread(lambda: sync_method(**kwargs))
        raise InvalidArguments(f"Office adapter does not support {op}")

    @staticmethod
    def _office_error_payload(exc: Exception, phase: str) -> dict:
        """Map Office adapter errors to the unified gateway error semantics."""
        from .drivers.office import OfficeError, OfficeReadOnly, OfficeStale, OfficeUnsupported

        if isinstance(exc, OfficeStale):
            return {"status": STATUS_STALE, "effect": "none", "error_kind": "stale",
                    "reason": str(exc)[:200], "next": "observe"}
        if isinstance(exc, OfficeReadOnly):
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "policy_refused",
                    "reason": str(exc)[:200]}
        if isinstance(exc, OfficeUnsupported):
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                    "reason": str(exc)[:200]}
        if isinstance(exc, OfficeError):
            return {"status": STATUS_FAILED, "effect": "none", "error_kind": "failed",
                    "reason": str(exc)[:200]}
        if phase == "write":
            return {"status": STATUS_UNKNOWN, "effect": "unconfirmed", "error_kind": "unknown",
                    "reason": f"{type(exc).__name__}: {exc}"[:200]}
        return {"status": STATUS_FAILED, "effect": "none", "error_kind": "failed",
                "reason": f"{type(exc).__name__}: {exc}"[:200]}

    @staticmethod
    def _office_verification(op: str, result: dict) -> dict:
        """Verification comes from the adapter's own read-back, never from intent."""
        status = "unknown"
        if isinstance(result.get("verified"), bool):
            status = "satisfied" if result["verified"] else "unsatisfied"
        elif result.get("written") is True:
            status = "satisfied"
        elif op in ("save", "save_as"):
            if result.get("saved") is True:
                status = "satisfied"
            elif result.get("saved") is False:
                status = "unsatisfied"
        elif op == "insert_table":
            if isinstance(result.get("table_index"), int):
                status = "satisfied"
        return {"status": status, "source": "office_com", "op": op,
                "revision": result.get("revision")}

    @staticmethod
    def _office_result_summary(result: dict) -> dict:
        """Scalar metadata safe for the journal (never document text/values)."""
        out = {}
        for key in ("app", "revision", "saved", "written", "verified", "table_index",
                    "index", "rows", "cols"):
            if key in result and isinstance(result[key], (str, int, float, bool)) and len(str(result[key])) <= 80:
                out[key] = result[key]
        return out

    async def office_read(self, ctx: TaskContext, *, app: str, op: str, args: dict | None = None) -> dict:
        """Read Excel/Word content through the closed Office tool enum.

        Reads use the same task authorization as every structured read, never
        touch the journal and never write to the document.
        """
        from . import office_tools as ot

        self._require(ctx)
        try:
            clean = ot.validate_office_request(app, op, args, write=False)
        except ot.OfficeToolError as exc:
            raise InvalidArguments(str(exc)) from exc
        try:
            adapter = self._office_adapter(app)
        except Exception as exc:  # noqa: BLE001 - adapter creation failure is unsupported
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                    "reason": f"Office adapter unavailable: {exc}"[:200]}
        if not self._office_has_method(adapter, op):
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                    "reason": f"Office adapter does not support {op}"}
        try:
            payload = self._office_invoke(adapter, op, clean)
            if isinstance(payload, Awaitable):
                payload = await payload
        except Exception as exc:  # noqa: BLE001 - unified error semantics
            fail = self._office_error_payload(exc, "read")
            return {k: v for k, v in fail.items() if k != "effect"}
        if not isinstance(payload, dict):
            return {"status": STATUS_UNKNOWN, "effect": "none", "error_kind": "unknown",
                    "reason": "Office adapter answered in an unexpected shape"}
        out = {"status": "ok", **payload}
        if self.context is not None:
            sync = getattr(self.context, "sync_office", None)
            if callable(sync):
                try:
                    sync(app=app, payload=out, op=op)
                except Exception:  # noqa: BLE001 - projection must not break reads
                    pass
        return out

    async def office_act(
        self,
        ctx: TaskContext,
        *,
        app: str,
        op: str,
        args: dict | None = None,
        expected_revision: int | None = None,
        _allow_sensitive: bool = False,
    ) -> dict:
        """Write Excel/Word content through the closed Office tool enum.

        Same trusted path as every structured write: task/attempt/scope
        authorization, write gate, machine lease, write-ahead journal,
        one-time confirmation for save/save_as, final dispatch fence and
        read-back verification by the adapter. The adapter never starts or
        quits a user's Office application.
        """
        from . import office_tools as ot

        self._require(ctx, write=True)
        try:
            clean = ot.validate_office_request(app, op, args, write=True)
        except ot.OfficeToolError as exc:
            raise InvalidArguments(str(exc)) from exc
        if expected_revision is not None and (
            isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0
        ):
            raise InvalidArguments("expected_revision must be a non-negative integer")
        action_id = f"off_{next(self._action_seq):03d}_{uuid.uuid4().hex[:6]}"
        action_name = ot.office_action_name(op)
        try:
            adapter = self._office_adapter(app)
        except Exception as exc:  # noqa: BLE001
            return self._refusal(action_id, STATUS_REFUSED, f"Office adapter unavailable: {exc}"[:200],
                                 error_kind="unsupported")
        if not self._office_has_method(adapter, op):
            return self._refusal(action_id, STATUS_REFUSED, f"Office adapter does not support {op}",
                                 error_kind="unsupported")
        confirmation_token: str | None = None
        if op in ot.OFFICE_CONFIRM_OPS and not _allow_sensitive:
            summary = ot.confirmation_summary(app, op, clean)
            if self.request_confirmation is None:
                try:
                    event = self.presentation.needs_confirmation(
                        task_id=ctx.task_id, task_revision=ctx.task_revision,
                        action_id=action_id, label=summary,
                    )
                    await self._publish_presentation(event)
                except Exception:  # noqa: BLE001
                    pass
                return self._refusal(action_id, STATUS_NEEDS_CONFIRMATION, summary[:200],
                                     next="ask_user", error_kind="needs_confirmation")
            token, decline = await self._request_confirmation(
                ctx,
                action_id=action_id,
                action=action_name,
                rec=None,
                state=None,
                model_id=None,
                args=clean,
                expected_state_revision=expected_revision,
                verify=None,
                why=summary,
                summary=summary,
            )
            if token is None:
                return self._refusal(action_id, STATUS_REFUSED,
                                     decline or "the action was not confirmed",
                                     next="do_not_retry", error_kind="policy_refused")
            confirmation_token = token
        kwargs = dict(clean)
        if expected_revision is not None:
            kwargs["expected_revision"] = expected_revision
        record: dict[str, Any] = {
            "action_id": action_id,
            "task_id": ctx.task_id,
            "task_revision": ctx.task_revision,
            "attempt_id": ctx.attempt_id,
            "scope_generation": ctx.scope_generation,
            "window_id": None,
            "entity_id": None,
            "action": action_name,
            "office_app": app,
            "office_op": op,
            "args": ot.sanitize_office_args(app, op, clean),
            "state_revision_before": expected_revision,
            "driver_generation": getattr(self.driver, "generation", None),
            "started_at": time.time(),
        }
        resource_reqs = [ResourceRequest(resource_key("office", app), WRITE)]
        if isinstance(clean.get("path"), str) and clean["path"]:
            resource_reqs.append(ResourceRequest(resource_key("document", clean["path"]), WRITE))
        try:
            async with self._action_guard(ctx.task_id, resource_reqs, physical=False):
                self._require(ctx, write=True)
                if confirmation_token is not None:
                    if not self._consume_confirmation(
                        confirmation_token, ctx,
                        action=action_name, rec=None, state=None, model_id=None,
                        args=clean, expected_state_revision=expected_revision, verify=None,
                    ):
                        return self._refusal(action_id, STATUS_STALE,
                                             "the request changed or the approval expired; ask again",
                                             next="observe", error_kind="stale")
                    record["confirmed"] = True
                # Write-ahead journal boundary: prepared + executing commit
                # before the COM adapter is called; failure forbids the write.
                if self.on_prepare is not None:
                    try:
                        prepared = self.on_prepare(record)
                        if isinstance(prepared, Awaitable):
                            await prepared
                    except Exception as exc:  # noqa: BLE001
                        return self._refusal(action_id, STATUS_REFUSED, f"journal unavailable: {exc}"[:200],
                                             next="do_not_retry")
                await self._present_action_started(record, None, None)
                # Final dispatch fence: re-check immutable task/attempt/scope
                # immediately before the COM call.
                self._dispatch_fence_checks += 1
                try:
                    self._require(ctx, write=True)
                except Refused as exc:
                    self._dispatch_fence_refusals += 1
                    record.update({"status": STATUS_REFUSED, "effect": "none", "reason": str(exc)[:200]})
                    await self._emit_action(record)
                    await self._present_action_result(record, None, None)
                    return self._envelope(record, None, None, ctx)
                try:
                    result = self._office_invoke(adapter, op, kwargs)
                    if isinstance(result, Awaitable):
                        result = await result
                except asyncio.CancelledError:
                    record.update({"status": STATUS_UNKNOWN, "effect": "unconfirmed",
                                   "reason": "cancelled after dispatch"})
                    await self._emit_action(record)
                    await self._present_action_result(record, None, None)
                    raise
                except Exception as exc:  # noqa: BLE001 - unified error semantics
                    fail = self._office_error_payload(exc, "write")
                    record.update({
                        "status": fail.get("status"),
                        "effect": fail.get("effect", "none"),
                        "reason": fail.get("reason"),
                        "error_kind": fail.get("error_kind"),
                    })
                    await self._emit_action(record)
                    await self._present_action_result(record, None, None)
                    return self._envelope(record, None, None, ctx)
                if not isinstance(result, dict):
                    record.update({"status": STATUS_UNKNOWN, "effect": "unconfirmed",
                                   "reason": "Office adapter answered in an unexpected shape"})
                    await self._emit_action(record)
                    await self._present_action_result(record, None, None)
                    return self._envelope(record, None, None, ctx)
                verification = self._office_verification(op, result)
                if verification["status"] == "satisfied":
                    status, effect = STATUS_VERIFIED, "confirmed"
                elif verification["status"] == "unsatisfied":
                    status, effect = STATUS_FAILED, "sent_not_verified"
                else:
                    status, effect = STATUS_UNVERIFIED, "unconfirmed"
                record.update({
                    "status": status,
                    "effect": effect,
                    "verification": verification,
                    "state_revision": result.get("revision"),
                    "office_result": self._office_result_summary(result),
                })
                await self._emit_action(record)
                await self._present_action_result(record, None, None)
                envelope = self._envelope(record, None, None, ctx)
                envelope["state_revision"] = result.get("revision")
                envelope["office"] = result
                return envelope
        except DesktopBusy as exc:
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])
        except ResourceTimeout as exc:
            return self._refusal(action_id, STATUS_REFUSED, f"resources busy: {str(exc)[:160]}",
                                 error_kind="resource_busy", next="observe")
        except Refused as exc:
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])

    # ------------------------------------------------------------- visual
    def _visual_check(self, *, write: bool = False) -> dict | None:
        """Trusted authorization + availability gate for visual fallback."""
        if not self.visual_authorized:
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "policy_refused",
                    "reason": "visual fallback is not authorized; enable it explicitly in settings"}
        if self.visual is None:
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                    "reason": "visual fallback is not available in this runtime"}
        try:
            available = bool(self.visual.available())
        except Exception:  # noqa: BLE001
            available = False
        if not available:
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                    "reason": "visual fallback is unavailable (local OCR or capture missing)"}
        if write:
            can_click = getattr(self.visual, "can_click", None)
            if callable(can_click) and not can_click():
                return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                        "reason": "visual click executor is not available"}
        return None

    async def visual_locate(
        self,
        ctx: TaskContext,
        *,
        window_id: str | None = None,
        query: str | None = None,
    ) -> dict:
        """Authorized window-region capture + local OCR + Set-of-Marks + fusion.

        Returns metadata/marks/fused candidates only; raw pixels never leave
        the visual module and never enter the model context or journal.
        """
        from .visual import CaptureDenied, CaptureError, VisualUnavailableError

        self._require(ctx)
        bad = self._visual_check()
        if bad is not None:
            return bad
        if query is not None and (not isinstance(query, str) or len(query) > 80):
            raise InvalidArguments("query must be a short string")
        model_id = await self._window_model(window_id)
        await self._refresh(model_id)
        state = self.env.window(model_id)
        if not self._allowed(state.key):
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "policy_refused",
                    "reason": "window is outside the authorized scope"}
        if state.status != FRESH:
            status = STATUS_STALE if state.status == STALE else STATUS_REFUSED
            return {"status": status, "effect": "none",
                    "error_kind": "stale" if status == STATUS_STALE else "unsupported",
                    "reason": f"window is {state.status}", "next": "observe"}
        if getattr(state.key, "platform", "") == "browser":
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                    "reason": "visual fallback does not capture the virtual managed-browser window; use DOM tools"}
        if state.minimized or not state.bounds:
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                    "reason": "window has no visible screen bounds"}
        try:
            bounds = tuple(int(v) for v in state.bounds)
            if len(bounds) != 4:
                raise ValueError("bounds")
        except Exception:  # noqa: BLE001
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                    "reason": "window bounds are invalid"}
        entities = [rec for rec in state.entities.values() if not getattr(rec, "secure", False)]
        try:
            session = await asyncio.to_thread(
                self.visual.locate,
                window_id=model_id,
                window_key=state.key.key(),
                window_hwnd=str(getattr(state.key, "native_window_id", "") or ""),
                window_pid=int(getattr(state.key, "pid", 0) or 0),
                bounds=bounds,
                structured_entities=entities,
                query=query,
                authorized=True,
            )
        except CaptureDenied as exc:
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "policy_refused",
                    "reason": str(exc)[:200]}
        except CaptureError as exc:
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "capture_failed",
                    "reason": str(exc)[:200]}
        except VisualUnavailableError as exc:
            return {"status": STATUS_REFUSED, "effect": "none", "error_kind": "unsupported",
                    "reason": str(exc)[:200]}
        except Exception as exc:  # noqa: BLE001
            return {"status": STATUS_FAILED, "effect": "none", "error_kind": "failed",
                    "reason": f"{type(exc).__name__}: {exc}"[:200]}
        payload = session.as_dict()
        payload["status"] = "ok"
        payload["window_id"] = model_id
        payload["state_revision"] = state.state_revision
        return payload

    async def visual_act(
        self,
        ctx: TaskContext,
        *,
        window_id: str,
        mark_id: str,
        expected_capture_revision: int,
        verify: Any = None,
        _allow_sensitive: bool = False,
    ) -> dict:
        """Click one captured visual mark through the trusted write path.

        Authorization/write gate, lease and target lock, write-ahead journal
        (metadata only), presentation, final dispatch fence, Win32 hit-test
        verified click, then optional fresh capture + OCR read-back verify.
        """
        from .visual import VisualPolicyError, VisualStaleError, VisualUnavailableError

        self._require(ctx, write=True)
        bad = self._visual_check(write=True)
        if bad is not None:
            return bad
        if not isinstance(mark_id, str) or not mark_id.strip() or len(mark_id) > 32:
            raise InvalidArguments("mark_id must be a short string")
        mark_id = mark_id.strip()
        if (
            isinstance(expected_capture_revision, bool)
            or not isinstance(expected_capture_revision, int)
            or expected_capture_revision < 0
        ):
            raise InvalidArguments("expected_capture_revision must be a non-negative integer")
        if verify is not None:
            if not isinstance(verify, dict) or set(verify) - {"text_contains"}:
                raise InvalidArguments("verify must be {'text_contains': '...'} or null")
            text = verify.get("text_contains")
            if not isinstance(text, str) or not text.strip() or len(text) > 120:
                raise InvalidArguments("verify.text_contains must be a short non-empty string")
            verify = {"text_contains": text.strip()}
        action_id = f"vis_{next(self._action_seq):03d}_{uuid.uuid4().hex[:6]}"
        model_id = await self._window_model(window_id)
        state = self.env.window(model_id)
        if not self._allowed(state.key):
            return self._refusal(action_id, STATUS_REFUSED, "window is outside the authorized scope",
                                 error_kind="policy_refused")
        if state.status != FRESH:
            status = STATUS_STALE if state.status == STALE else STATUS_REFUSED
            return self._refusal(action_id, status, f"window is {state.status}", next="observe",
                                 error_kind="stale" if status == STATUS_STALE else "unsupported")
        if getattr(state.key, "platform", "") == "browser":
            return self._refusal(action_id, STATUS_REFUSED,
                                 "visual fallback does not click the virtual managed-browser window",
                                 error_kind="unsupported")
        if state.minimized or not state.bounds:
            return self._refusal(action_id, STATUS_REFUSED, "window has no visible screen bounds",
                                 error_kind="unsupported")
        bounds = tuple(int(v) for v in state.bounds)
        try:
            session, mark = self.visual.validate_target(
                window_id=model_id, mark_id=mark_id, expected_revision=expected_capture_revision
            )
        except VisualStaleError as exc:
            return self._refusal(action_id, STATUS_STALE, str(exc)[:200], next="observe", error_kind="stale")
        except Exception as exc:  # noqa: BLE001
            return self._refusal(action_id, STATUS_FAILED, str(exc)[:200], error_kind="unknown")
        if session.window_key != state.key.key() or tuple(session.window_bounds) != bounds:
            return self._refusal(action_id, STATUS_STALE,
                                 "the window moved or changed since the visual capture; locate again",
                                 next="observe", error_kind="stale")
        if mark.sensitive and not _allow_sensitive:
            try:
                event = self.presentation.needs_confirmation(
                    task_id=ctx.task_id, task_revision=ctx.task_revision,
                    action_id=action_id, label="该视觉目标是敏感字段，需要你确认后才能操作",
                )
                await self._publish_presentation(event)
            except Exception:  # noqa: BLE001
                pass
            return self._refusal(action_id, STATUS_NEEDS_CONFIRMATION,
                                 "the visual target looks like a sensitive field; it needs explicit confirmation",
                                 next="ask_user", error_kind="needs_confirmation")
        # OCR labels and AI-generated icon captions are not trusted proof
        # that a click is benign. Keep redacted fields on the stricter path
        # above. An ordinary sensitive action still requires one owner grant.
        confirmation_token = None
        visual_args = {"mark_id": mark_id, "capture_revision": expected_capture_revision,
                       "bbox": list(mark.bbox), "label": mark.label}
        if not _allow_sensitive and (
            sensitive_target(mark.label) or ctx.commit_intent or
            not any(ch.isalnum() for ch in mark.label) or
            (mark.kind == "icon" and (ctx.task_id in self._typed_tasks or
                                      ctx.task_id in self._unresolved_commits))
        ):
            why = "visual click may submit, send or pay"
            if self.request_confirmation is None:
                return self._refusal(action_id, STATUS_NEEDS_CONFIRMATION, why, next="ask_user",
                                     error_kind="needs_confirmation")
            summary = sanitize_label(
                f'Allow one click on "{mark.label[:40]}" in {state.app_name or "this window"}? '
                "This may submit, send or pay.", 160)
            confirmation_token, decline = await self._request_confirmation(
                ctx, action_id=action_id, action="visual_click", rec=None, state=state, model_id=model_id,
                args=visual_args, expected_state_revision=expected_capture_revision, verify=verify,
                why=why, summary=summary,
            )
            if not confirmation_token:
                return self._refusal(action_id, STATUS_REFUSED, decline or why, next="do_not_retry")
        record: dict[str, Any] = {
            "action_id": action_id,
            "task_id": ctx.task_id,
            "task_revision": ctx.task_revision,
            "attempt_id": ctx.attempt_id,
            "scope_generation": ctx.scope_generation,
            "window_id": model_id,
            "entity_id": None,
            "action": "visual_click",
            "args": {"action": "visual_click", "mark_id": mark_id, "label_length": len(mark.label)},
            "visual": {
                "mark_id": mark_id,
                "mark_source": mark.source,
                "mark_kind": mark.kind,
                "confidence": round(float(mark.confidence), 3),
                "capture_revision": int(expected_capture_revision),
                "coordinate_space": "global_physical_px",
                "bbox": {"x": mark.bbox[0], "y": mark.bbox[1], "w": mark.bbox[2], "h": mark.bbox[3]},
                "window_bounds": list(bounds),
                "sensitive": bool(mark.sensitive),
                "label_length": len(mark.label),
            },
            "state_revision_before": state.state_revision,
            "driver_generation": getattr(self.driver, "generation", None),
            "started_at": time.time(),
        }
        resource_reqs = [
            ResourceRequest(f"window:{model_id}", WRITE),
            ResourceRequest(PHYSICAL_INPUT, WRITE),
        ]
        try:
            async with self._action_guard(ctx.task_id, resource_reqs, physical=True):
                self._require(ctx, write=True)
                lock = self._lock(model_id)
                await lock.acquire()
                try:
                    self._require(ctx, write=True)
                    state = self.env.window(model_id)
                    if not self._allowed(state.key):
                        return self._refusal(action_id, STATUS_REFUSED,
                                             "window is outside the authorized scope", error_kind="policy_refused")
                    if state.status != FRESH:
                        status = STATUS_STALE if state.status == STALE else STATUS_REFUSED
                        return self._refusal(action_id, status, f"window is {state.status}", next="observe",
                                             error_kind="stale" if status == STATUS_STALE else "unsupported")
                    if tuple(int(v) for v in (state.bounds or ())) != bounds:
                        return self._refusal(action_id, STATUS_STALE,
                                             "the window moved or resized since the visual capture; locate again",
                                             next="observe", error_kind="stale")
                    try:
                        current_session, current_mark = self.visual.validate_target(
                            window_id=model_id, mark_id=mark_id, expected_revision=expected_capture_revision
                        )
                        if current_mark != mark or current_session.window_key != state.key.key():
                            return self._refusal(action_id, STATUS_STALE, "visual target changed", next="observe")
                    except VisualStaleError as exc:
                        return self._refusal(action_id, STATUS_STALE, str(exc)[:200], next="observe",
                                             error_kind="stale")
                    if confirmation_token:
                        if not self._consume_confirmation(
                            confirmation_token, ctx, action="visual_click", rec=None, state=state,
                            model_id=model_id, args=visual_args, expected_state_revision=expected_capture_revision,
                            verify=verify,
                        ):
                            return self._refusal(action_id, STATUS_STALE, "approval expired", next="observe")
                        record["confirmed"] = True
                    if self.on_prepare is not None:
                        try:
                            prepared = self.on_prepare(record)
                            if isinstance(prepared, Awaitable):
                                await prepared
                        except Exception as exc:  # noqa: BLE001
                            return self._refusal(action_id, STATUS_REFUSED,
                                                 f"journal unavailable: {exc}"[:200], next="do_not_retry")
                    await self._present_action_started(record, state, None)
                    self._dispatch_fence_checks += 1
                    try:
                        self._require(ctx, write=True)
                    except Refused as exc:
                        self._dispatch_fence_refusals += 1
                        record.update({"status": STATUS_REFUSED, "effect": "none", "reason": str(exc)[:200]})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        return self._envelope(record, state, model_id, ctx)
                    try:
                        if confirmation_token:
                            self._unresolved_commits.add(ctx.task_id)
                        click_result = await asyncio.to_thread(
                            self.visual.click,
                            window_id=model_id,
                            mark_id=mark_id,
                            expected_revision=expected_capture_revision,
                            window_key=state.key.key(),
                            window_bounds=bounds,
                        )
                    except asyncio.CancelledError:
                        record.update({"status": STATUS_UNKNOWN, "effect": "unconfirmed",
                                       "reason": "cancelled after dispatch"})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        raise
                    except VisualStaleError as exc:
                        record.update({"status": STATUS_STALE, "effect": "none",
                                       "reason": str(exc)[:200], "error_kind": "stale"})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        return self._envelope(record, state, model_id, ctx)
                    except (VisualPolicyError, VisualUnavailableError) as exc:
                        record.update({"status": STATUS_REFUSED, "effect": "none",
                                       "reason": str(exc)[:200], "error_kind": "policy_refused"})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        return self._envelope(record, state, model_id, ctx)
                    except Exception as exc:  # noqa: BLE001
                        record.update({"status": STATUS_UNKNOWN, "effect": "unconfirmed",
                                       "reason": f"{type(exc).__name__}: {exc}"[:200], "error_kind": "unknown"})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        return self._envelope(record, state, model_id, ctx)
                    if isinstance(click_result, dict):
                        record["click"] = {k: click_result[k] for k in ("point", "backend") if k in click_result}
                    verification: dict | None = None
                    if verify is not None:
                        try:
                            verification = await asyncio.to_thread(
                                self.visual.verify_text,
                                window_bounds=bounds,
                                expected_text=verify["text_contains"],
                                authorized=True,
                            )
                        except Exception as exc:  # noqa: BLE001
                            verification = {"status": "unknown", "source": "visual_ocr",
                                            "reason": f"{type(exc).__name__}: {exc}"[:160]}
                        if verification.get("status") == "satisfied":
                            status, effect = STATUS_VERIFIED, "confirmed"
                        elif verification.get("status") == "unsatisfied":
                            status, effect = STATUS_FAILED, "sent_not_verified"
                        else:
                            status, effect = STATUS_UNKNOWN, "unconfirmed"
                    else:
                        status, effect = STATUS_UNVERIFIED, "unconfirmed"
                    record.update({
                        "status": status,
                        "effect": effect,
                        "verification": verification,
                        "state_revision": state.state_revision,
                    })
                    if confirmation_token and status == STATUS_VERIFIED:
                        self._unresolved_commits.discard(ctx.task_id)
                    await self._emit_action(record)
                    await self._present_action_result(record, state, None)
                    envelope = self._envelope(record, state, model_id, ctx)
                    envelope["capture_revision"] = int(expected_capture_revision)
                    envelope["visual"] = dict(record["visual"])
                    if "click" in record:
                        envelope["click"] = record["click"]
                    return envelope
                finally:
                    lock.release()
        except DesktopBusy as exc:
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])
        except ResourceTimeout as exc:
            return self._refusal(action_id, STATUS_REFUSED, f"resources busy: {str(exc)[:160]}",
                                 error_kind="resource_busy", next="observe")
        except Refused as exc:
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])

    async def visual_type(
        self,
        ctx: TaskContext,
        *,
        window_id: str,
        mark_id: str,
        expected_capture_revision: int,
        text: str,
        verify: Any = None,
        _allow_sensitive: bool = False,
    ) -> dict:
        """Focus one captured visual mark and type Unicode text into it.

        Same trusted write path as visual_act (authorization, write gate,
        lease/target lock, journal metadata, presentation, dispatch fence,
        OCR read-back verification). Sensitive marks are refused pending
        confirmation; the typed text is never written to the journal.
        """
        from .visual import VisualPolicyError, VisualStaleError, VisualUnavailableError

        self._require(ctx, write=True)
        bad = self._visual_check(write=True)
        if bad is not None:
            return bad
        if not isinstance(mark_id, str) or not mark_id.strip() or len(mark_id) > 32:
            raise InvalidArguments("mark_id must be a short string")
        mark_id = mark_id.strip()
        if (
            isinstance(expected_capture_revision, bool)
            or not isinstance(expected_capture_revision, int)
            or expected_capture_revision < 0
        ):
            raise InvalidArguments("expected_capture_revision must be a non-negative integer")
        if not isinstance(text, str) or not text or len(text) > 200:
            raise InvalidArguments("text must be 1..200 characters")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise InvalidArguments("text must not contain control characters")
        if verify is not None:
            if not isinstance(verify, dict) or set(verify) - {"text_contains"}:
                raise InvalidArguments("verify must be {'text_contains': '...'} or null")
            expected = verify.get("text_contains")
            if not isinstance(expected, str) or not expected.strip() or len(expected) > 120:
                raise InvalidArguments("verify.text_contains must be a short non-empty string")
            verify = {"text_contains": expected.strip()}
        action_id = f"vty_{next(self._action_seq):03d}_{uuid.uuid4().hex[:6]}"
        model_id = await self._window_model(window_id)
        state = self.env.window(model_id)
        if not self._allowed(state.key):
            return self._refusal(action_id, STATUS_REFUSED, "window is outside the authorized scope",
                                 error_kind="policy_refused")
        if state.status != FRESH:
            status = STATUS_STALE if state.status == STALE else STATUS_REFUSED
            return self._refusal(action_id, status, f"window is {state.status}", next="observe",
                                 error_kind="stale" if status == STATUS_STALE else "unsupported")
        if getattr(state.key, "platform", "") == "browser":
            return self._refusal(action_id, STATUS_REFUSED,
                                 "visual fallback does not type into the virtual managed-browser window",
                                 error_kind="unsupported")
        if state.minimized or not state.bounds:
            return self._refusal(action_id, STATUS_REFUSED, "window has no visible screen bounds",
                                 error_kind="unsupported")
        bounds = tuple(int(v) for v in state.bounds)
        try:
            session, mark = self.visual.validate_target(
                window_id=model_id, mark_id=mark_id, expected_revision=expected_capture_revision
            )
        except VisualStaleError as exc:
            return self._refusal(action_id, STATUS_STALE, str(exc)[:200], next="observe", error_kind="stale")
        except Exception as exc:  # noqa: BLE001
            return self._refusal(action_id, STATUS_FAILED, str(exc)[:200], error_kind="unknown")
        if session.window_key != state.key.key() or tuple(session.window_bounds) != bounds:
            return self._refusal(action_id, STATUS_STALE,
                                 "the window moved or changed since the visual capture; locate again",
                                 next="observe", error_kind="stale")
        if mark.sensitive and not _allow_sensitive:
            try:
                event = self.presentation.needs_confirmation(
                    task_id=ctx.task_id, task_revision=ctx.task_revision,
                    action_id=action_id, label="该视觉目标是敏感字段，需要你确认后才能输入",
                )
                await self._publish_presentation(event)
            except Exception:  # noqa: BLE001
                pass
            return self._refusal(action_id, STATUS_NEEDS_CONFIRMATION,
                                 "the visual target looks like a sensitive field; it needs explicit confirmation",
                                 next="ask_user", error_kind="needs_confirmation")
        record: dict[str, Any] = {
            "action_id": action_id,
            "task_id": ctx.task_id,
            "task_revision": ctx.task_revision,
            "attempt_id": ctx.attempt_id,
            "scope_generation": ctx.scope_generation,
            "window_id": model_id,
            "entity_id": None,
            "action": "visual_type",
            "args": {"action": "visual_type", "mark_id": mark_id,
                     "label_length": len(mark.label), "text_length": len(text)},
            "visual": {
                "mark_id": mark_id,
                "mark_source": mark.source,
                "mark_kind": mark.kind,
                "confidence": round(float(mark.confidence), 3),
                "capture_revision": int(expected_capture_revision),
                "coordinate_space": "global_physical_px",
                "bbox": {"x": mark.bbox[0], "y": mark.bbox[1], "w": mark.bbox[2], "h": mark.bbox[3]},
                "window_bounds": list(bounds),
                "sensitive": bool(mark.sensitive),
                "label_length": len(mark.label),
                "text_length": len(text),
            },
            "state_revision_before": state.state_revision,
            "driver_generation": getattr(self.driver, "generation", None),
            "started_at": time.time(),
        }
        resource_reqs = [
            ResourceRequest(f"window:{model_id}", WRITE),
            ResourceRequest(PHYSICAL_INPUT, WRITE),
        ]
        try:
            async with self._action_guard(ctx.task_id, resource_reqs, physical=True):
                self._require(ctx, write=True)
                lock = self._lock(model_id)
                await lock.acquire()
                try:
                    self._require(ctx, write=True)
                    state = self.env.window(model_id)
                    if not self._allowed(state.key):
                        return self._refusal(action_id, STATUS_REFUSED,
                                             "window is outside the authorized scope", error_kind="policy_refused")
                    if state.status != FRESH:
                        status = STATUS_STALE if state.status == STALE else STATUS_REFUSED
                        return self._refusal(action_id, status, f"window is {state.status}", next="observe",
                                             error_kind="stale" if status == STATUS_STALE else "unsupported")
                    if tuple(int(v) for v in (state.bounds or ())) != bounds:
                        return self._refusal(action_id, STATUS_STALE,
                                             "the window moved or resized since the visual capture; locate again",
                                             next="observe", error_kind="stale")
                    try:
                        self.visual.validate_target(
                            window_id=model_id, mark_id=mark_id, expected_revision=expected_capture_revision
                        )
                    except VisualStaleError as exc:
                        return self._refusal(action_id, STATUS_STALE, str(exc)[:200], next="observe",
                                             error_kind="stale")
                    if self.on_prepare is not None:
                        try:
                            prepared = self.on_prepare(record)
                            if isinstance(prepared, Awaitable):
                                await prepared
                        except Exception as exc:  # noqa: BLE001
                            return self._refusal(action_id, STATUS_REFUSED,
                                                 f"journal unavailable: {exc}"[:200], next="do_not_retry")
                    await self._present_action_started(record, state, None)
                    self._dispatch_fence_checks += 1
                    try:
                        self._require(ctx, write=True)
                    except Refused as exc:
                        self._dispatch_fence_refusals += 1
                        record.update({"status": STATUS_REFUSED, "effect": "none", "reason": str(exc)[:200]})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        return self._envelope(record, state, model_id, ctx)
                    try:
                        self._typed_tasks.add(ctx.task_id)
                        typed = await asyncio.to_thread(
                            self.visual.type_text,
                            window_id=model_id,
                            mark_id=mark_id,
                            expected_revision=expected_capture_revision,
                            text=text,
                            window_key=state.key.key(),
                            window_bounds=bounds,
                        )
                    except asyncio.CancelledError:
                        record.update({"status": STATUS_UNKNOWN, "effect": "unconfirmed",
                                       "reason": "cancelled after dispatch"})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        raise
                    except VisualStaleError as exc:
                        record.update({"status": STATUS_STALE, "effect": "none",
                                       "reason": str(exc)[:200], "error_kind": "stale"})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        return self._envelope(record, state, model_id, ctx)
                    except (VisualPolicyError, VisualUnavailableError) as exc:
                        record.update({"status": STATUS_REFUSED, "effect": "none",
                                       "reason": str(exc)[:200], "error_kind": "policy_refused"})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        return self._envelope(record, state, model_id, ctx)
                    except Exception as exc:  # noqa: BLE001
                        record.update({"status": STATUS_UNKNOWN, "effect": "unconfirmed",
                                       "reason": f"{type(exc).__name__}: {exc}"[:200], "error_kind": "unknown"})
                        await self._emit_action(record)
                        await self._present_action_result(record, state, None)
                        return self._envelope(record, state, model_id, ctx)
                    if isinstance(typed, dict):
                        record["input"] = {"typed_length": int(typed.get("typed_length", len(text))),
                                           "backend": str(typed.get("backend", "win32-keyboard"))}
                    verification: dict | None = None
                    if verify is not None:
                        try:
                            verification = await asyncio.to_thread(
                                self.visual.verify_text,
                                window_bounds=bounds,
                                expected_text=verify["text_contains"],
                                authorized=True,
                            )
                        except Exception as exc:  # noqa: BLE001
                            verification = {"status": "unknown", "source": "visual_ocr",
                                            "reason": f"{type(exc).__name__}: {exc}"[:160]}
                        if verification.get("status") == "satisfied":
                            status, effect = STATUS_VERIFIED, "confirmed"
                        elif verification.get("status") == "unsatisfied":
                            status, effect = STATUS_FAILED, "sent_not_verified"
                        else:
                            status, effect = STATUS_UNKNOWN, "unconfirmed"
                    else:
                        status, effect = STATUS_UNVERIFIED, "unconfirmed"
                    record.update({
                        "status": status,
                        "effect": effect,
                        "verification": verification,
                        "state_revision": state.state_revision,
                    })
                    await self._emit_action(record)
                    await self._present_action_result(record, state, None)
                    envelope = self._envelope(record, state, model_id, ctx)
                    envelope["capture_revision"] = int(expected_capture_revision)
                    envelope["visual"] = dict(record["visual"])
                    if "input" in record:
                        envelope["input"] = record["input"]
                    return envelope
                finally:
                    lock.release()
        except DesktopBusy as exc:
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])
        except ResourceTimeout as exc:
            return self._refusal(action_id, STATUS_REFUSED, f"resources busy: {str(exc)[:160]}",
                                 error_kind="resource_busy", next="observe")
        except Refused as exc:
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])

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
    @staticmethod
    def _refusal(action_id: str, status: str, reason: str, **extra: Any) -> dict:
        out = {"action_id": action_id, "status": status, "effect": "none", "reason": reason}
        out.update(extra)
        return out

    @staticmethod
    def _validate_entity_target(rec: EntityRecord, action: str, allow_sensitive: bool) -> tuple[str, str] | None:
        if rec.secure:
            return STATUS_REFUSED, "password-like controls cannot be read or acted on"
        if rec.enabled is False:
            return STATUS_REFUSED, "the control is disabled"
        ok, why = _check_action_capability(action, rec)
        if not ok:
            return STATUS_REFUSED, why
        if not rec.element_token:
            return STATUS_STALE, "no current element token; observe first"
        if not allow_sensitive and (sensitive_target(rec.name) or sensitive_target(rec.automation_id)):
            return (
                STATUS_NEEDS_CONFIRMATION,
                f"'{rec.name}' looks like an irreversible action and needs explicit confirmation",
            )
        return None

    def _commit_risk(self, ctx, action, rec, args, state):
        """Adapt upstream 855d3ee to UIA, browser and key-based operations.

        A missing name, glyph-only button or generic label cannot establish
        that the control is harmless. A context flag can only add checks.
        """
        typed = ctx.task_id in self._typed_tasks
        unresolved = ctx.task_id in self._unresolved_commits
        if action in ("invoke", "click") and rec is not None:
            label = (rec.name or "").strip().casefold()
            generic = label in {"button", "icon", "ok", "yes", "confirm", "continue",
                                "确定", "确认", "继续", "按钮", "是"}
            if not any(c.isalnum() for c in label) or (generic and (typed or ctx.commit_intent or unresolved)):
                return "an unnamed or ambiguous control may submit, send or pay"
        if action in ("hotkey", "press_key") and (typed or ctx.commit_intent or unresolved):
            keys = args.get("keys", []) if action == "hotkey" else [args.get("key")]
            if isinstance(keys, list) and any(str(k).strip().casefold() in {"return", "enter"} for k in keys):
                if ctx.commit_intent or unresolved or getattr(getattr(state, "key", None), "platform", "") == "browser":
                    return "this key may submit, send or pay"
        return None

    async def _finish_unknown(
        self,
        ctx: TaskContext,
        record: dict,
        state: WindowState | None,
        rec: EntityRecord | None,
        reason: str,
        refresh: dict | None = None,
    ) -> dict:
        record.update(
            {
                "status": STATUS_UNKNOWN,
                "effect": "unconfirmed",
                "reason": reason[:200],
                "state_revision": state.state_revision if state is not None else None,
                "refresh_status": refresh.get("status") if isinstance(refresh, dict) else None,
            }
        )
        await self._emit_action(record)
        await self._present_action_result(record, state, rec)
        return self._envelope(record, state, record.get("window_id"), ctx)

    def _envelope(self, record: dict, state: WindowState | None, model_id: str | None, ctx: TaskContext) -> dict:
        out = {
            "action_id": record["action_id"],
            "status": record.get("status"),
            "effect": record.get("effect", "none"),
            "state_revision": state.state_revision if state is not None else None,
            "verification": record.get("verification"),
            "state": self.env.project(window_id=model_id, task_id=ctx.task_id, task_revision=ctx.task_revision)
            if (state is not None and model_id is not None and model_id in self.env.windows)
            else None,
            "next": ("continue" if record.get("status") == STATUS_VERIFIED else
                     "do_not_retry" if record.get("status") == STATUS_UNKNOWN else "observe"),
        }
        if record.get("reason"):
            out["reason"] = record["reason"]
        if record.get("error_kind"):
            out["error_kind"] = record["error_kind"]
        return out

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
        _dispatch_guard=None,
    ) -> dict:
        self._require(ctx, write=True)
        if not isinstance(action, str) or action not in ACTIONS:
            raise InvalidArguments(f"action must be one of {', '.join(ACTIONS)}")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise InvalidArguments("args must be an object")
        if expected_state_revision is not None and (
            isinstance(expected_state_revision, bool) or not isinstance(expected_state_revision, int)
        ):
            raise InvalidArguments("expected_state_revision must be an integer")
        if entity_id is not None and (not isinstance(entity_id, str) or not entity_id or len(entity_id) > 64):
            raise InvalidArguments("entity_id must be a short string")
        action_id = f"act_{next(self._action_seq):03d}_{uuid.uuid4().hex[:6]}"

        # ---- preflight (cheap refusals before waiting for the machine lease)
        rec: EntityRecord | None = None
        state: WindowState | None = None
        model_id: str | None = None
        if action in ENTITY_ACTIONS and entity_id is None:
            return self._refusal(action_id, STATUS_REFUSED, f"{action} needs an entity_id")
        if entity_id is not None:
            res = self.env.resolve_entity(entity_id)
            status = res["status"]
            if status == "stale":
                return self._refusal(action_id, STATUS_STALE, res.get("reason") or "stale target", next="observe")
            if status == "ambiguous":
                return self._refusal(action_id, STATUS_AMBIGUOUS, res.get("reason") or "ambiguous target")
            if status != "found":
                return self._refusal(action_id, "not_found", res.get("reason") or "entity not found")
            rec = res["record"]
            state = res["window"]
            model_id = res["window_id"]
            if window_id is not None and window_id != model_id:
                return self._refusal(action_id, STATUS_REFUSED, "the entity belongs to another window")
        elif window_id is not None or action != "launch":
            model_id = await self._window_model(window_id)
            state = self.env.window(model_id)

        if action != "launch" and state is None:
            return self._refusal(action_id, "not_found", "no target window")
        if state is not None:
            if not self._allowed(state.key):
                return self._refusal(action_id, STATUS_REFUSED, "window is outside the authorized scope")
            if state.status != FRESH:
                status = STATUS_STALE if state.status == STALE else ("not_found" if state.status in ("gone", "closed") else STATUS_UNKNOWN)
                return self._refusal(action_id, status, f"window is {state.status}")
            if expected_state_revision is not None and expected_state_revision != state.state_revision:
                return self._refusal(
                    action_id, STATUS_STALE,
                    f"state revision is {state.state_revision}, not {expected_state_revision}",
                    state_revision=state.state_revision, next="observe",
                )
        confirmation_token: str | None = None
        if action in ENTITY_ACTIONS and rec is not None:
            problem = self._validate_entity_target(rec, action, _allow_sensitive)
        else:
            problem = _sensitive_window_action(action, args)
        if problem is None and not _allow_sensitive:
            risk = self._commit_risk(ctx, action, rec, args, state)
            if risk:
                problem = (STATUS_NEEDS_CONFIRMATION, risk)
        if problem is not None:
            status, why = problem
            if status == STATUS_NEEDS_CONFIRMATION and not _allow_sensitive:
                if self.request_confirmation is None:
                    try:
                        event = self.presentation.needs_confirmation(
                            task_id=ctx.task_id, task_revision=ctx.task_revision,
                            action_id=action_id, label=why,
                        )
                        await self._publish_presentation(event)
                    except Exception:  # noqa: BLE001
                        pass
                    return self._refusal(action_id, status, why, next="ask_user")
                token, decline = await self._request_confirmation(
                    ctx,
                    action_id=action_id,
                    action=action,
                    rec=rec,
                    state=state,
                    model_id=model_id,
                    args=args,
                    expected_state_revision=expected_state_revision,
                    verify=verify,
                    why=why,
                )
                if token is None:
                    return self._refusal(
                        action_id, STATUS_REFUSED, decline or "the action was not confirmed",
                        next="do_not_retry",
                    )
                confirmation_token = token
            else:
                return self._refusal(action_id, status, why, **({"next": "ask_user"} if status == STATUS_NEEDS_CONFIRMATION else {}))

        record: dict[str, Any] = {
            "action_id": action_id,
            "task_id": ctx.task_id,
            "task_revision": ctx.task_revision,
            "attempt_id": ctx.attempt_id,
            "scope_generation": ctx.scope_generation,
            "window_id": model_id,
            "entity_id": rec.entity_id if rec is not None else None,
            "action": action,
            "args": _sanitize_args(action, args),
            "state_revision_before": state.state_revision if state is not None else None,
            "driver_generation": getattr(self.driver, "generation", None),
            "started_at": time.time(),
        }
        resource_reqs, needs_physical = self._resources_for_action(action, state, model_id)

        try:
            async with self._action_guard(ctx.task_id, resource_reqs, physical=needs_physical):
                # ---- inside the lease: re-authorize, refresh and revalidate
                # the exact attempt/target before anything is dispatched.
                self._require(ctx, write=True)
                if model_id is not None:
                    if not self._allowed(self.env.window(model_id).key):
                        return self._refusal(action_id, STATUS_REFUSED, "window is outside the authorized scope")
                lock = self._lock(model_id) if model_id is not None else None
                if lock is not None:
                    await lock.acquire()
                try:
                    refresh: dict | None = None
                    if model_id is not None:
                        refresh = await self._refresh_locked(model_id)
                        state = self.env.window(model_id)
                        if state.status != FRESH:
                            return self._refusal(
                                action_id,
                                STATUS_STALE if state.status == STALE else STATUS_UNKNOWN,
                                f"window is {state.status}",
                                next="observe",
                            )
                        if entity_id is not None:
                            res = self.env.resolve_entity(entity_id)
                            if res["status"] != "found":
                                status = res["status"]
                                mapped = STATUS_STALE if status == "stale" else (
                                    STATUS_AMBIGUOUS if status == "ambiguous" else "not_found"
                                )
                                return self._refusal(action_id, mapped, res.get("reason") or "entity is no longer current", next="observe")
                            rec = res["record"]
                            state = res["window"]
                            if not self._allowed(state.key):
                                return self._refusal(action_id, STATUS_REFUSED, "window is outside the authorized scope")
                            if state.status != FRESH:
                                return self._refusal(action_id, STATUS_STALE, f"window is {state.status}", next="observe")
                            if window_id is not None and window_id != res["window_id"]:
                                return self._refusal(action_id, STATUS_REFUSED, "the entity belongs to another window")
                        if expected_state_revision is not None and expected_state_revision != state.state_revision:
                            return self._refusal(
                                action_id, STATUS_STALE,
                                f"state revision is {state.state_revision}, not {expected_state_revision}",
                                state_revision=state.state_revision, next="observe",
                            )
                    confirmed = bool(_allow_sensitive)
                    if confirmation_token is not None:
                        # Lease-inner revalidation of the one-time approval:
                        # same task/attempt/scope, same target identity and
                        # state revision, same action/args/verify. Consumed
                        # once only after every check passes.
                        if not self._consume_confirmation(
                            confirmation_token,
                            ctx,
                            action=action,
                            rec=rec,
                            state=state,
                            model_id=model_id,
                            args=args,
                            expected_state_revision=expected_state_revision,
                            verify=verify,
                        ):
                            return self._refusal(
                                action_id, STATUS_STALE,
                                "the target changed or the approval expired; ask again",
                                next="observe",
                            )
                        confirmed = True
                        confirmation_token = None
                    if action in ENTITY_ACTIONS and rec is not None:
                        problem = self._validate_entity_target(rec, action, confirmed)
                    else:
                        problem = _sensitive_window_action(action, args) if not confirmed else None
                    if problem is None and not confirmed:
                        risk = self._commit_risk(ctx, action, rec, args, state)
                        if risk:
                            problem = (STATUS_NEEDS_CONFIRMATION, risk)
                    if problem is not None:
                        status, why = problem
                        return self._refusal(
                            action_id, status, why,
                            **({"next": "ask_user"} if status == STATUS_NEEDS_CONFIRMATION else {}),
                        )

                    pre: dict = {}
                    if state is not None and state.snapshot is not None:
                        pre = {
                            "tree_revision": state.snapshot.tree_revision,
                            "snapshot_id": state.snapshot.snapshot_id,
                            "driver_generation": state.snapshot.driver_generation,
                        }
                    target: dict = {}
                    if action in ENTITY_ACTIONS and rec is not None:
                        target = {"element_token": rec.element_token, "row": rec.row, "entity_id": rec.entity_id}
                    record["entity_id"] = rec.entity_id if rec is not None else None
                    record["state_revision_before"] = state.state_revision if state is not None else None
                    if confirmed and not _allow_sensitive:
                        record["confirmed"] = True

                    # ---- write-ahead journal boundary: durable prepared +
                    # executing MUST commit before the driver sees anything.
                    if self.on_prepare is not None:
                        try:
                            prepared = self.on_prepare(record)
                            if isinstance(prepared, Awaitable):
                                await prepared
                        except Exception as exc:  # noqa: BLE001 - journal failure forbids the write
                            return self._refusal(
                                action_id, STATUS_REFUSED, f"journal unavailable: {exc}"[:200], next="do_not_retry"
                            )

                    await self._present_action_started(record, state, rec)
                    # V3 final dispatch fence: after every await and journal step,
                    # immediately before the native call, re-check the immutable
                    # task/attempt/scope/lease state. A cancellation or revision
                    # that landed during presentation/journal must not dispatch.
                    self._dispatch_fence_checks += 1
                    try:
                        self._require(ctx, write=True)
                        if _dispatch_guard is not None:
                            try:
                                valid = _dispatch_guard() is True
                            except Exception:
                                valid = False
                            if not valid:
                                raise Refused("local action authorization expired")
                    except Refused as exc:
                        self._dispatch_fence_refusals += 1
                        record.update({
                            "status": STATUS_REFUSED,
                            "effect": "none",
                            "reason": str(exc)[:200],
                            "state_revision": state.state_revision if state is not None else None,
                        })
                        await self._emit_action(record)
                        await self._present_action_result(record, state, rec)
                        return self._envelope(record, state, model_id, ctx)
                    try:
                        if action in ("type_text", "set_value"):
                            self._typed_tasks.add(ctx.task_id)
                        if confirmed and action in ("click", "invoke", "press_key", "hotkey"):
                            self._unresolved_commits.add(ctx.task_id)
                        result = await self.driver.invoke(
                            state.key if state is not None else None,
                            target,
                            action,
                            args,
                            preconditions=pre,
                            session=self.session_label,
                        )
                    except asyncio.CancelledError:
                        # The input may already have been sent: persist unknown
                        # before propagating cancellation.
                        await self._finish_unknown(ctx, record, state, rec, "cancelled after dispatch")
                        raise
                    except StaleState as exc:
                        if model_id is not None:
                            await self._refresh_locked(model_id)
                            state = self.env.window(model_id)
                        record.update(
                            {
                                "status": STATUS_STALE,
                                "effect": "none",
                                "reason": str(exc)[:200],
                                "state_revision": state.state_revision if state is not None else None,
                            }
                        )
                        await self._emit_action(record)
                        await self._present_action_result(record, state, rec)
                        return self._envelope(record, state, model_id, ctx)
                    except (InvalidArguments, Refused, DriverUnavailable) as exc:
                        record.update(
                            {"status": STATUS_REFUSED, "effect": "none", "reason": str(exc)[:200],
                             "state_revision": state.state_revision if state is not None else None}
                        )
                        await self._emit_action(record)
                        await self._present_action_result(record, state, rec)
                        return self._envelope(record, state, model_id, ctx)
                    except Exception as exc:  # noqa: BLE001 - outcome uncertain after dispatch
                        return await self._finish_unknown(ctx, record, state, rec, f"{type(exc).__name__}: {exc}")

                    if not isinstance(result, dict):
                        return await self._finish_unknown(ctx, record, state, rec, "driver answered in an unknown shape")
                    if not result.get("ok"):
                        status = result.get("status") if result.get("status") in (STATUS_REFUSED, STATUS_UNKNOWN) else STATUS_FAILED
                        record.update(
                            {
                                "status": status,
                                "effect": "unconfirmed" if status == STATUS_UNKNOWN else "none",
                                "reason": str(result.get("reason") or "the driver refused the action")[:200],
                                "state_revision": state.state_revision if state is not None else None,
                            }
                        )
                        await self._emit_action(record)
                        await self._present_action_result(record, state, rec)
                        return self._envelope(record, state, model_id, ctx)

                    # Publish the new state before verification: the read-back
                    # is the evidence for the caller and later actions.
                    if model_id is not None and model_id in self.env.windows:
                        refresh = await self._refresh_locked(model_id)
                        state = self.env.window(model_id)
                    verification: dict | None = None
                    if verify is not None and state is not None:
                        verification = self._verify_spec(state, rec, verify)
                        if verification["status"] == "satisfied":
                            status, effect = STATUS_VERIFIED, "confirmed"
                        elif verification["status"] == "unsatisfied":
                            status, effect = STATUS_FAILED, "sent_not_verified"
                        else:
                            status, effect = STATUS_UNKNOWN, "unconfirmed"
                    else:
                        status, effect = STATUS_UNVERIFIED, "unconfirmed"
                    record.update(
                        {
                            "status": status,
                            "effect": effect,
                            "verification": verification,
                            "state_revision": state.state_revision if state is not None else None,
                            "refresh_status": refresh.get("status") if isinstance(refresh, dict) else None,
                        }
                    )
                    if confirmed and status == STATUS_VERIFIED and action in ("click", "invoke", "press_key", "hotkey"):
                        self._unresolved_commits.discard(ctx.task_id)
                    await self._emit_action(record)
                    await self._present_action_result(record, state, rec)
                    return self._envelope(record, state, model_id, ctx)
                finally:
                    if lock is not None:
                        lock.release()
        except DesktopBusy as exc:
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])
        except ResourceTimeout as exc:
            return self._refusal(action_id, STATUS_REFUSED, f"resources busy: {str(exc)[:160]}",
                                 error_kind="resource_busy", next="observe")
        except Refused as exc:
            # Lost authorization/scope/attempt before dispatch: no write happened.
            return self._refusal(action_id, STATUS_REFUSED, str(exc)[:200])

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
        try:
            ttl = int(ttl_ms if ttl_ms is not None else 60000)
        except (TypeError, ValueError):
            raise InvalidArguments("ttl_ms must be an integer") from None
        ttl = max(1000, min(ttl, 600000))
        wanted = [str(f) for f in fields][:8] if isinstance(fields, list) else ["role", "name", "value"]
        now = time.monotonic()
        self._prune_subscriptions(now)
        # One subscription per (task, entity, fields): a repeated subscribe
        # renews the existing entry instead of piling up duplicates.
        for sub_id, sub in self._subscriptions.items():
            if (
                sub.get("entity_id") == entity_id
                and sub.get("task_id") == ctx.task_id
                and sub.get("fields") == wanted
            ):
                sub["expires_at"] = now + ttl / 1000.0
                sub["task_revision"] = int(ctx.task_revision)
                sub["attempt_id"] = ctx.attempt_id
                sub["scope_generation"] = ctx.scope_generation
                if self.coordinator is not None:
                    self.coordinator.mark_dirty(res["window_id"])
                return {
                    "status": "ok",
                    "subscription_id": sub_id,
                    "entity_id": entity_id,
                    "window_id": res["window_id"],
                    "ttl_ms": ttl,
                    "renewed": True,
                }
        if len(self._subscriptions) >= MAX_SUBSCRIPTIONS:
            return {"status": STATUS_REFUSED, "reason": "too many subscriptions"}
        sub_id = f"sub_{len(self._subscriptions) + 1:03d}"
        self._subscriptions[sub_id] = {
            "subscription_id": sub_id,
            "entity_id": entity_id,
            "window_id": res["window_id"],
            "task_id": ctx.task_id,
            "task_revision": int(ctx.task_revision),
            "attempt_id": ctx.attempt_id,
            "scope_generation": ctx.scope_generation,
            "fields": wanted,
            "expires_at": now + ttl / 1000.0,
            "created_at": now,
        }
        if self.coordinator is not None:
            self.coordinator.mark_dirty(res["window_id"])
        return {"status": "ok", "subscription_id": sub_id, "entity_id": entity_id, "window_id": res["window_id"], "ttl_ms": ttl}

    def subscription_view(self) -> list[dict]:
        """Resolve current subscriptions against the live environment.

        Returns entries shaped like the Overlay follow protocol:
        ``{"subscription_id", "entity_id", "window_id", "status": "upsert"|"remove",
        "fields": {...}, "state_revision": ..., "fresh": bool}``.
        """
        now = time.monotonic()
        self._prune_subscriptions(now)
        out: list[dict] = []
        for sub_id, sub in self._subscriptions.items():
            res = self.env.resolve_entity(sub["entity_id"])
            if res["status"] == "found":
                rec: EntityRecord = res["record"]
                state: WindowState = res["window"]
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
                        "task_id": sub.get("task_id"),
                        "status": "upsert",
                        "fields": fields,
                        "state_revision": state.state_revision,
                        "fresh": state.status == FRESH,
                        "observed_at_ns": state.observed_at_ns,
                    }
                )
            else:
                out.append(
                    {
                        "subscription_id": sub_id,
                        "entity_id": sub["entity_id"],
                        "window_id": sub["window_id"],
                        "task_id": sub.get("task_id"),
                        "status": "remove",
                        "reason": res["status"],
                        "fresh": False,
                    }
                )
        return out

    # ------------------------------------------------------------ annotate
    async def annotate(
        self,
        ctx: TaskContext,
        *,
        op: str = "upsert",
        annotation_id: str | None = None,
        entity_id: str | None = None,
        kind: str = "outline",
        style: str = "accent",
        label: str | None = None,
        follow: bool = False,
        ttl_ms: int | None = None,
        response_id: str | None = None,
    ) -> dict:
        """Model-facing ``desktop_annotate``: bounded, entity-bound overlays.

        The model supplies only an entity id, plain text, a closed style/kind
        enum and a bounded TTL; the gateway resolves the entity under the
        current task/scope and derives the rectangle/identity itself. A
        password-like or stale/ambiguous entity is refused. This is never a
        permission confirmation and never writes to the desktop."""
        self._require(ctx)
        action = str(op or "upsert").strip().lower()
        if action not in ("upsert", "remove", "clear"):
            raise InvalidArguments("op must be upsert, remove or clear")
        if action == "clear":
            event = self.presentation.annotation_clear(task_id=ctx.task_id)
            await self._publish_presentation(event)
            return {"status": "ok", "op": "clear", "event_id": event["event_id"]}
        if action == "remove":
            if not isinstance(annotation_id, str) or not annotation_id.strip() or len(annotation_id) > 128:
                raise InvalidArguments("remove needs a short annotation_id")
            event = self.presentation.annotation_remove(annotation_id.strip(), task_id=ctx.task_id)
            await self._publish_presentation(event)
            return {"status": "ok", "op": "remove", "annotation_id": annotation_id.strip()}
        # upsert
        if not isinstance(entity_id, str) or not entity_id or len(entity_id) > 64:
            raise InvalidArguments("upsert needs entity_id")
        res = self.env.resolve_entity(entity_id)
        if res["status"] != "found":
            return {"status": res["status"], "reason": res.get("reason") or "entity not found"}
        rec: EntityRecord = res["record"]
        state: WindowState = res["window"]
        if state.status != FRESH:
            return {"status": STATUS_STALE, "reason": f"window is {state.status}"}
        if rec.secure:
            return {"status": STATUS_REFUSED, "reason": "password-like controls cannot be annotated"}
        if rec.ambiguous:
            return {"status": STATUS_AMBIGUOUS, "reason": "the target control is ambiguous"}
        ann_id = annotation_id if isinstance(annotation_id, str) and annotation_id.strip() else f"ann-{entity_id}"
        if len(ann_id) > 128:
            raise InvalidArguments("annotation_id must be at most 128 characters")
        out = self.presentation.annotation_upsert(
            task_id=ctx.task_id,
            task_revision=ctx.task_revision,
            annotation_id=ann_id.strip(),
            entity_id=entity_id,
            window_id=res["window_id"],
            state_revision=state.state_revision,
            frame=rec.frame,
            kind=kind,
            style=style,
            label=label,
            follow=bool(follow),
            ttl_ms=ttl_ms,
            response_id=response_id,
        )
        if out.get("status") != "ok":
            return out
        event = out["event"]
        await self._publish_presentation(event)
        if follow and self.coordinator is not None:
            self.coordinator.mark_dirty(res["window_id"])
        ann = event.get("annotation") or {}
        return {
            "status": "ok",
            "op": "upsert",
            "annotation_id": ann.get("annotation_id"),
            "entity_id": entity_id,
            "window_id": res["window_id"],
            "kind": ann.get("kind"),
            "style": ann.get("style"),
            "ttl_ms": ann.get("ttl_ms"),
            "event_id": event["event_id"],
        }

    async def presentation_events(self, since_seq: int = 0) -> list[dict]:
        """Expire finished annotations and return trusted events after a seq."""
        for event in self.presentation.expire():
            await self._publish_presentation(event)
        return self.presentation.events_since(since_seq)

    # ---------------------------------------------------------- presentation
    async def _publish_presentation(self, event: dict) -> None:
        if self.on_presentation is None:
            return
        try:
            out = self.on_presentation(event)
            if isinstance(out, Awaitable):
                await out
        except Exception:  # noqa: BLE001 - presentation never breaks the action
            pass

    async def _present_action_started(self, record: dict, state: WindowState | None, rec: EntityRecord | None) -> None:
        try:
            event = self.presentation.action_started(
                task_id=record["task_id"],
                task_revision=int(record["task_revision"]),
                action_id=record["action_id"],
                action=record["action"],
                entity_id=rec.entity_id if rec is not None else None,
                window_id=record.get("window_id"),
                state_revision=state.state_revision if state is not None else None,
                frame=rec.frame if rec is not None else None,
                attempt_id=record.get("attempt_id"),
            )
            await self._publish_presentation(event)
        except Exception:  # noqa: BLE001
            pass

    async def _present_action_result(self, record: dict, state: WindowState | None, rec: EntityRecord | None) -> None:
        try:
            live = state.entities.get(rec.entity_id) if (state is not None and rec is not None) else None
            frame = live.frame if live is not None else (rec.frame if rec is not None else None)
            event = self.presentation.action_result(
                task_id=record["task_id"],
                task_revision=int(record["task_revision"]),
                action_id=record["action_id"],
                action=record["action"],
                status=str(record.get("status") or "unknown"),
                outcome=str(record.get("status") or "unknown"),
                entity_id=rec.entity_id if rec is not None else None,
                window_id=record.get("window_id"),
                state_revision=state.state_revision if state is not None else None,
                frame=frame,
                attempt_id=record.get("attempt_id"),
            )
            await self._publish_presentation(event)
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- batch
    async def batch(
        self,
        ctx: TaskContext,
        *,
        actions: list[dict],
        stop_on_failure: bool = True,
    ) -> dict:
        self._require(ctx, write=True)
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
        for step in normalized:
            # Re-check the attempt and gate on every step: a pause/revise/stop
            # between steps stops the batch before another write.
            try:
                self._require(ctx, write=True)
            except Exception as exc:  # noqa: BLE001
                stopped = True
                reason = f"step {step['id']} stopped before dispatch: {str(exc)[:160]}"
                results.append({"id": step["id"], "status": STATUS_REFUSED, "stage": "admission", "reason": reason})
                break
            target = step["window_id"]
            if target is None and step["entity_id"]:
                res = self.env.resolve_entity(step["entity_id"])
                target = res.get("window_id")
            if target is None:
                target = self.env.active_window
            # Fresh observation for the step: preconditions never trust a
            # cached projection that may have changed while the model thought.
            fresh_state: WindowState | None = None
            if target is not None and target in self.env.windows and step["action"] != "launch":
                try:
                    await self._refresh(target)
                    fresh_state = self.env.window(target)
                except Exception as exc:  # noqa: BLE001
                    stopped = True
                    reason = f"step {step['id']} could not observe its target: {str(exc)[:160]}"
                    results.append({"id": step["id"], "status": STATUS_STALE, "stage": "observe", "reason": reason})
                    break
            if step["requires"] is not None:
                req = step["requires"] if isinstance(step["requires"], list) else [step["requires"]]
                if fresh_state is None:
                    stopped = True
                    reason = f"step {step['id']} requires a target window"
                    results.append({"id": step["id"], "status": STATUS_UNKNOWN, "stage": "requires"})
                    break
                pre = self._eval_predicates(fresh_state, req)
                if pre["status"] != "satisfied":
                    stopped = True
                    reason = f"step {step['id']} requires not satisfied ({step['action']})"
                    results.append({"id": step["id"], "status": pre["status"], "stage": "requires"})
                    break
            expected_rev = step["expected_state_revision"]
            if expected_rev is None and fresh_state is not None and step["action"] != "launch":
                expected_rev = fresh_state.state_revision
            try:
                out = await self.act(
                    ctx,
                    action=step["action"],
                    entity_id=step["entity_id"],
                    window_id=step["window_id"],
                    args=step["args"],
                    expected_state_revision=expected_rev,
                    verify=step["verify"],
                    _allow_sensitive=False,
                )
            except InvalidArguments:
                raise
            except Refused as exc:
                out = {"status": STATUS_REFUSED, "reason": str(exc)[:200], "effect": "none"}
            results.append({"id": step["id"], **out})
            if out.get("state") and isinstance(out["state"].get("task_view"), dict):
                last_window = out["state"]["task_view"].get("window_id") or last_window
            status = out.get("status")
            if status == STATUS_VERIFIED:
                completed.append(step["id"])
                verified.append(step["id"])
                continue
            if status == STATUS_UNVERIFIED:
                completed.append(step["id"])
            # Not verified: the batch stops unless the caller explicitly allows
            # continuing past a definitely-not-sent failure.
            stopped = True
            reason = reason or f"step {step['id']} stopped with status {status}"
            continue_safe = (
                not stop_on_failure
                and status == STATUS_FAILED
                and out.get("effect") == "none"
            )
            if not continue_safe:
                break
        pending = [s["id"] for s in normalized if s["id"] not in completed]
        latest = None
        if last_window is not None and last_window in self.env.windows:
            latest = self.env.project(window_id=last_window, task_id=ctx.task_id, task_revision=ctx.task_revision)
        ok = not stopped or (not stop_on_failure and not pending)
        return {
            "status": "completed" if ok else "stopped",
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
