"""V3 WP5 — resource-aware asynchronous scheduling.

A small, self-contained lease table over the existing asyncio runtime:

- resources are normalised identities derived from the actual target (window,
  app, canonical document path/id, browser tab, Office instance, physical
  input, or a conservative global ``unknown:serial``);
- reads share when no writer is present; writes are exclusive; physical input
  is globally exclusive; unknown resources serialise conservatively;
- multi-resource requests acquire keys in a fixed sorted order (all-or-none),
  waits are cancellable without leaking reservations, and release always
  happens in ``finally``; a caller must not hold a lease while waiting for a
  model or a user confirmation (acquire only around the actual dispatch);
- a resource lease is not a permission grant: Gateway authorization,
  confirmation and the final dispatch fence remain mandatory.

This module is the scheduler foundation; parallel multi-task execution is not
enabled by default in this preview (the existing production queue remains
serialized).
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import os
import time
from dataclasses import dataclass
from typing import Iterable

from .locking import NamedResourceMutex

_PROCESS_POLL_S = 0.01

READ = "read"
WRITE = "write"
PHYSICAL_INPUT = "physical:input"
UNKNOWN_SERIAL = "unknown:serial"


class ResourceTimeout(TimeoutError):
    """The resource lease could not be acquired before the deadline."""


@dataclass(frozen=True)
class ResourceRequest:
    key: str
    mode: str = READ

    def __post_init__(self) -> None:
        if self.mode not in (READ, WRITE):
            raise ValueError("resource mode must be read or write")
        if not isinstance(self.key, str) or not self.key:
            raise ValueError("resource key must be a non-empty string")


def normalize_path(path: str | None) -> str:
    """Canonical identity for a file/document path across aliases and case."""
    if not path:
        return ""
    try:
        p = os.path.normcase(os.path.abspath(os.path.expanduser(str(path))))
        p = os.path.normpath(p)
        return p.replace("\\", "/")
    except Exception:  # noqa: BLE001
        return str(path).replace("\\", "/").casefold()


def canonical_key(key: str) -> str:
    """Normalize a caller-supplied key (document paths are compared canonically)."""
    k = str(key or "")
    if k.startswith("document:"):
        return "document:" + normalize_path(k[len("document:"):])
    return k


def resource_key(scope: str, identifier: str | None = None, *, aliases: dict[str, str] | None = None) -> str:
    """Build a normalised resource key from a target scope/identity."""
    s = str(scope or "").strip().casefold()
    ident = str(identifier or "").strip()
    if aliases and ident in aliases:
        ident = aliases[ident]
    if s in ("document", "file", "path"):
        return "document:" + normalize_path(ident)
    if s in ("window", "app", "tab", "browser", "office", "instance"):
        return f"{s}:{ident.casefold() if s != 'window' else ident}"
    if s == "physical":
        return PHYSICAL_INPUT
    if s == "unknown":
        return UNKNOWN_SERIAL
    return f"{s}:{ident.casefold()}"


def derive_action_resources(
    action: str,
    *,
    window_id: str | None = None,
    app: str | None = None,
    document_id: str | None = None,
    path: str | None = None,
    tab_id: str | None = None,
    office_instance: str | None = None,
    physical: bool = True,
    aliases: dict[str, str] | None = None,
) -> list[ResourceRequest]:
    """Derive read/write resources from the actual target of an action.

    Model-provided resource hints are never trusted; only the trusted gateway
    should call this with the resolved window/entity/tab/document identities.
    """
    a = str(action or "").strip().casefold()
    reqs: list[ResourceRequest] = []
    if window_id:
        reqs.append(ResourceRequest(resource_key("window", window_id), READ))
    if a in ("observe", "read", "find", "verify", "wait", "list", "subscribe"):
        if document_id or path:
            reqs.append(ResourceRequest(resource_key("document", document_id or path), READ))
        if tab_id:
            reqs.append(ResourceRequest(resource_key("tab", tab_id), READ))
        return reqs or [ResourceRequest(f"window:{window_id or 'unknown'}", READ)]
    if a in ("launch", "open_app"):
        reqs.append(ResourceRequest(resource_key("app", app or window_id or "unknown"), WRITE))
        return reqs
    if a in ("navigate", "browser_navigate", "browser_submit", "click_tab"):
        reqs.append(ResourceRequest(resource_key("tab", tab_id or window_id or "unknown"), WRITE))
        if physical:
            reqs.append(ResourceRequest(PHYSICAL_INPUT, WRITE))
        return reqs
    if a in ("set_value", "type_text", "set_range", "set_cell", "save", "replace_paragraph", "insert_table"):
        target = document_id or path or office_instance
        if target:
            reqs.append(ResourceRequest(resource_key("document", target), WRITE))
        elif window_id:
            reqs.append(ResourceRequest(f"window:{window_id}", WRITE))
        else:
            reqs.append(ResourceRequest(UNKNOWN_SERIAL, WRITE))
        if physical and a in ("type_text",):
            reqs.append(ResourceRequest(PHYSICAL_INPUT, WRITE))
        return reqs
    if a in ("invoke", "click", "press_key", "hotkey", "scroll", "select", "toggle", "expand", "drag"):
        if window_id:
            reqs.append(ResourceRequest(f"window:{window_id}", WRITE))
        if document_id or path:
            reqs.append(ResourceRequest(resource_key("document", document_id or path), WRITE))
        if physical and a in ("click", "press_key", "hotkey", "scroll", "drag", "invoke"):
            reqs.append(ResourceRequest(PHYSICAL_INPUT, WRITE))
        return reqs or [ResourceRequest(UNKNOWN_SERIAL, WRITE)]
    return [ResourceRequest(UNKNOWN_SERIAL, WRITE)]


class ResourceLease:
    """A held all-or-none set of resources; release is idempotent."""

    def __init__(self, scheduler: "ResourceScheduler", task_id: str, requests: list[ResourceRequest],
                 lease_id: int, process_keys: list[str] | None = None):
        self.scheduler = scheduler
        self.task_id = task_id
        self.requests = tuple(requests)
        self.lease_id = lease_id
        self.released = False
        # Keys for which this lease holds a reference on a cross-process OS
        # mutex (``None`` when cross-process coordination is disabled).
        self._process_keys = list(process_keys or ())

    async def __aenter__(self) -> "ResourceLease":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        self.scheduler._release(self)


class ResourceScheduler:
    """Read/write lease table with fixed-order acquisition and cancellation.

    ``cross_process=True`` additionally serialises *write* leases per resource
    key across OS processes using a non-blocking poll over Windows named
    mutexes (``Local\\AivelaRes_<sha256(canonical_key)>``). Keys are acquired
    in the same sorted order as the in-process table, so two processes
    requesting multiple keys cannot deadlock; a contended key makes the
    caller poll until its ``timeout_s`` deadline and then raise
    ``ResourceTimeout`` (mapped by Gateway to a ``resource_busy`` refusal).
    Disjoint keys proceed concurrently. Only writes participate; reads remain
    in-process-only. The default (``cross_process=False``) preserves the
    original in-process behavior.
    """

    def __init__(self, *, cross_process: bool = False):
        self._holders: dict[str, list[tuple[int, str, str]]] = {}
        self._leases: dict[int, ResourceLease] = {}
        self._waiters: dict[int, asyncio.Event] = {}
        self._ids = itertools.count(1)
        self._waiter_ids = itertools.count(1)
        self.cross_process = bool(cross_process)
        # canonical write key -> [NamedResourceMutex, reference count]. The
        # refcount supports re-entrant leases held by the same task; the OS
        # mutex is acquired once and released when the last lease drops it.
        self._process_mutexes: dict[str, list] = {}
        self.acquires = 0
        self.conflicts = 0
        self.cancelled_waits = 0

    def _conflict(self, key: str, mode: str, task_id: str) -> bool:
        holders = self._holders.get(key, [])
        if not holders:
            return False
        # Re-entrant only for the same task (avoids self-deadlock while a task
        # holds two reads of the same resource); across tasks every write is
        # exclusive and a read waits for a write.
        for _lid, holder_task, holder_mode in holders:
            if holder_task == task_id:
                continue
            if mode == WRITE or holder_mode == WRITE:
                return True
        return False

    async def acquire(self, task_id: str, requests: Iterable[ResourceRequest | tuple[str, str] | str],
                      *, timeout_s: float | None = None, process_wide: bool | None = None) -> ResourceLease:
        """Acquire all requested resources or wait; cancellation leaves no reservation.

        ``process_wide`` overrides the scheduler's ``cross_process`` setting
        for this call (``None`` uses the scheduler default). Cross-process
        mutexes apply only to ``WRITE`` resources.
        """
        task = str(task_id or "").strip()
        if not task:
            raise ValueError("acquire needs a task_id")
        reqs: list[ResourceRequest] = []
        for r in requests:
            if isinstance(r, ResourceRequest):
                reqs.append(r)
            elif isinstance(r, (tuple, list)) and len(r) == 2:
                reqs.append(ResourceRequest(str(r[0]), str(r[1])))
            else:
                reqs.append(ResourceRequest(str(r), READ))
        # Deduplicate to the strongest mode; fixed sorted key order prevents deadlocks.
        merged: dict[str, str] = {}
        for r in reqs:
            key = canonical_key(r.key)
            if merged.get(key) != WRITE:
                merged[key] = WRITE if r.mode == WRITE or merged.get(key) == WRITE else READ
        ordered = [ResourceRequest(k, merged[k]) for k in sorted(merged)]
        deadline = None if timeout_s is None else time.monotonic() + max(0.0, float(timeout_s))
        use_cross = self.cross_process if process_wide is None else bool(process_wide)
        write_keys = [r.key for r in ordered if r.mode == WRITE] if use_cross else []
        lid = next(self._ids)
        while True:
            if self._try_reserve(task, ordered, lid):
                lease = ResourceLease(self, task, ordered, lid)
                self._leases[lid] = lease
                if write_keys:
                    try:
                        await self._acquire_process_mutexes(lease, write_keys, deadline, task)
                    except asyncio.CancelledError:
                        self.cancelled_waits += 1
                        lease.release()
                        raise
                    except ResourceTimeout:
                        self.conflicts += 1
                        lease.release()
                        raise
                    except BaseException:
                        lease.release()
                        raise
                self.acquires += 1
                return lease
            self.conflicts += 1
            if deadline is not None and time.monotonic() >= deadline:
                raise ResourceTimeout(f"timed out waiting for resources for task {task}")
            wid = next(self._waiter_ids)
            event = asyncio.Event()
            self._waiters[wid] = event
            try:
                if deadline is None:
                    await event.wait()
                else:
                    remaining = max(0.0, deadline - time.monotonic())
                    await asyncio.wait_for(event.wait(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                self.cancelled_waits += 1
                raise ResourceTimeout(f"timed out waiting for resources for task {task}") from exc
            except asyncio.CancelledError:
                self.cancelled_waits += 1
                raise
            finally:
                self._waiters.pop(wid, None)

    async def _acquire_process_mutexes(self, lease: ResourceLease, write_keys: list[str],
                                       deadline: float | None, task_id: str) -> None:
        """Acquire per-key OS mutexes in sorted key order without blocking.

        Called with the in-process reservation already held; on timeout or
        cancellation the caller releases the lease, which drops every mutex
        reference recorded so far.
        """
        for key in write_keys:
            entry = self._process_mutexes.get(key)
            if entry is not None:
                # Re-entrant write lease held by the same task (the in-process
                # table already rejected any other task): share the OS mutex.
                entry[1] += 1
                lease._process_keys.append(key)
                continue
            mutex = NamedResourceMutex(key)
            while True:
                if mutex.try_acquire():
                    self._process_mutexes[key] = [mutex, 1]
                    lease._process_keys.append(key)
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    raise ResourceTimeout(
                        f"timed out waiting for cross-process resource {key!r} for task {task_id}"
                    )
                await asyncio.sleep(_PROCESS_POLL_S)

    def _release_process_key(self, key: str) -> None:
        entry = self._process_mutexes.get(key)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] <= 0:
            self._process_mutexes.pop(key, None)
            entry[0].release()

    def _try_reserve(self, task_id: str, ordered: list[ResourceRequest], lease_id: int) -> bool:
        for req in ordered:
            if self._conflict(req.key, req.mode, task_id):
                return False
        # No awaits between check and insertion: atomic in the event loop.
        for req in ordered:
            self._holders.setdefault(req.key, []).append((lease_id, task_id, req.mode))
        return True

    def _release(self, lease: ResourceLease) -> None:
        # Match by lease id so releasing one of several re-entrant leases held
        # by the same task can never drop another lease's holder entry.
        for req in lease.requests:
            holders = self._holders.get(req.key)
            if not holders:
                continue
            for i, (lid, _task, _mode) in enumerate(holders):
                if lid == lease.lease_id:
                    del holders[i]
                    break
            if not holders:
                self._holders.pop(req.key, None)
        # Drop OS mutexes before waking local waiters so a woken task sees the
        # cross-process key free on its first poll.
        for key in reversed(lease._process_keys):
            self._release_process_key(key)
        lease._process_keys.clear()
        self._leases.pop(lease.lease_id, None)
        for event in list(self._waiters.values()):
            event.set()

    # introspection for tests/diagnostics
    def holders(self) -> dict[str, list[dict]]:
        return {key: [{"task_id": t, "mode": m} for _l, t, m in vals] for key, vals in self._holders.items()}

    def waiting(self) -> int:
        return len(self._waiters)

    def held_by(self, task_id: str) -> list[str]:
        return sorted(k for k, vals in self._holders.items() if any(t == task_id for _l, t, _m in vals))

    def process_holders(self) -> dict[str, int]:
        """Cross-process write keys currently held by this scheduler (diagnostics)."""
        return {key: int(entry[1]) for key, entry in self._process_mutexes.items()}


def derived_keys(requests: Iterable[ResourceRequest]) -> list[tuple[str, str]]:
    return [(r.key, r.mode) for r in requests]


__all__ = [
    "PHYSICAL_INPUT",
    "READ",
    "ResourceLease",
    "ResourceRequest",
    "ResourceScheduler",
    "ResourceTimeout",
    "UNKNOWN_SERIAL",
    "WRITE",
    "derive_action_resources",
    "derived_keys",
    "normalize_path",
    "resource_key",
]
