"""Multi-window structured desktop environment (V2, WP2).

Holds one :class:`WindowState` per observed window, with its own
``state_revision`` and bounded diff ring, and assigns long-lived opaque ids:

- ``win_001``  a window instance (backed by a real ``WindowKey``);
- ``el_001``   a logical element inside a window, kept across observations
  by fingerprint (role + automation id + name + parent path) when that
  fingerprint is unique; otherwise the element is marked ambiguous and never
  resolved into a click.

The private identifiers (native hwnd, driver snapshot id, element token) stay
inside this module/gateway; projections expose only the opaque ids.

Rules from the V2 guide that are enforced here, not in the caller:

- a late or older-generation observation never overwrites newer state;
- a failed/partial observation keeps the last good data and marks the window
  ``stale`` (an empty tree is never presented as "the window is empty");
- a password-like element keeps no value;
- a window close invalidates its entities; a different window's state is not
  cleared just because the foreground changed.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .contracts import (
    CLOSED,
    COMPLETE,
    FRESH,
    GONE,
    PARTIAL,
    SCHEMA_VERSION,
    STALE,
    UNAVAILABLE,
    UNKNOWN,
    SnapshotHandle,
    WindowInfo,
    WindowKey,
    WindowObservation,
    looks_password_field,
)

DEFAULT_MAX_DIFFS = 64
DEFAULT_CONTROL_LIMIT = 60


@dataclass
class EntityRecord:
    entity_id: str
    window_id: str
    row: int | None
    element_token: str | None
    role: str
    name: str | None
    automation_id: str | None
    parent_row: int | None
    parent_entity_id: str | None
    parent_path: str
    depth: int | None
    actions: list[str]
    enabled: bool | None
    selected: bool | None
    value: str | None
    secure: bool
    frame: tuple[int, int, int, int] | None
    fingerprint: str
    ambiguous: bool = False
    extra: dict = field(default_factory=dict)

    def as_view(self, *, include_value: bool = False) -> dict:
        out: dict[str, Any] = {
            "entity_id": self.entity_id,
            "role": self.role,
            "name": self.name,
            "parent_id": self.parent_entity_id,
            "enabled": self.enabled,
            "selected": self.selected,
            "source": "uia",
            "available_actions": list(self.actions),
            "observation_status": "fresh",
        }
        if self.secure:
            out["secure"] = True
        elif include_value and self.value is not None:
            out["value"] = self.value
        if self.frame is not None:
            out["frame"] = list(self.frame)
        if self.ambiguous:
            out["ambiguous"] = True
        for key in ("checked", "expanded", "toggle_state", "layer"):
            if key in self.extra and self.extra[key] is not None:
                out[key] = self.extra[key]
        return out


@dataclass
class WindowState:
    model_id: str
    key: WindowKey
    title: str = ""
    app_name: str = ""
    bounds: tuple[int, int, int, int] | None = None
    is_on_screen: bool = True
    minimized: bool = False
    z_index: int | None = None
    status: str = UNKNOWN
    completeness: str = UNAVAILABLE
    source: str = ""
    snapshot: SnapshotHandle | None = None
    observed_at_ns: int | None = None
    state_revision: int = 0
    entities: dict[str, EntityRecord] = field(default_factory=dict)
    gone: dict[str, EntityRecord] = field(default_factory=dict)
    diffs: deque = field(default_factory=lambda: deque(maxlen=DEFAULT_MAX_DIFFS))
    unavailable_reason: str | None = None

    @property
    def complete(self) -> bool:
        return self.completeness == COMPLETE

    def available_operations(self) -> list[str]:
        ops: list[str] = ["observe", "find", "read", "verify"]
        for rec in self.entities.values():
            if rec.secure:
                continue
            if "invoke" in rec.actions:
                ops.append("invoke")
            if "set_value" in rec.actions:
                ops.append("set_value")
            if "text" in rec.actions:
                ops.append("type_text")
        out: list[str] = []
        for op in ops:
            if op not in out:
                out.append(op)
        return out

    def index_view(self) -> dict:
        return {
            "window_id": self.model_id,
            "app": self.app_name or None,
            "title": self.title or None,
            "state_revision": self.state_revision,
            "status": self.status,
            "complete": self.complete,
            "coverage": "interactive",
            "source": self.source or None,
            "available_operations": self.available_operations(),
        }


def _element_fingerprint(role: str, automation_id: str | None, name: str | None, parent_path: str) -> str:
    return f"{role}|{automation_id or ''}|{name or ''}|{parent_path}"


def _parent_path(elements: list[dict], index: int) -> str:
    """Walk parent_row links to a short path, e.g. ``Window/Document``."""
    parts: list[str] = []
    seen: set[int] = set()
    cur = elements[index].get("parent_row") if 0 <= index < len(elements) else None
    while isinstance(cur, int) and 0 <= cur < len(elements) and cur not in seen and len(parts) < 12:
        seen.add(cur)
        parent = elements[cur]
        label = parent.get("name") or parent.get("role") or ""
        if label:
            parts.append(str(label)[:60])
        cur = parent.get("parent_row")
    parts.reverse()
    return "/".join(parts)[:200]


def _changed_fields(old: EntityRecord, new: EntityRecord) -> dict:
    fields: dict[str, list] = {}
    for name in ("role", "name", "automation_id", "enabled", "selected", "value", "frame", "actions", "ambiguous", "secure"):
        a, b = getattr(old, name), getattr(new, name)
        if a != b:
            fields[name] = [a, b]
    return fields


class DesktopRegistry:
    """The multi-window state store (one instance per runtime generation)."""

    def __init__(self, *, max_diffs: int = DEFAULT_MAX_DIFFS, driver_generation: str | None = None):
        self.max_diffs = max_diffs
        self.windows: dict[str, WindowState] = {}
        self._key_to_id: dict[str, str] = {}
        self._next_window = 1
        self._next_entity = 1
        self.desktop_revision = 0
        self.scope_generation = 0
        self.driver_generation = driver_generation
        self.active_window: str | None = None
        self.last_changes: dict | None = None
        self._desktop_log: deque = deque(maxlen=max_diffs)

    # ------------------------------------------------------------- lifecycle
    def note_driver_generation(self, generation: str | None) -> bool:
        """A restart of the driver invalidates every snapshot/token.

        Returns True when the generation changed and state was invalidated."""
        if generation is None:
            return False
        if self.driver_generation is None:
            self.driver_generation = generation
            return False
        if generation == self.driver_generation:
            return False
        self.driver_generation = generation
        self._invalidate_all("driver generation changed")
        return True

    def set_scope_generation(self, generation: int) -> bool:
        """Authorization generation from the trusted caller. A change clears
        all model-visible state and operation tokens."""
        if not isinstance(generation, int) or isinstance(generation, bool):
            return False
        if generation == self.scope_generation:
            return False
        self.scope_generation = generation
        self._invalidate_all("scope generation changed")
        return True

    def revoke(self, reason: str = "authorization revoked") -> None:
        self._invalidate_all(reason)

    def _invalidate_all(self, reason: str) -> None:
        self.windows.clear()
        self._key_to_id.clear()
        self.desktop_revision += 1
        self.last_changes = None
        self._desktop_log.append(
            {
                "desktop_revision": self.desktop_revision,
                "reason": reason,
                "added": [],
                "removed": [],
                "modified": [],
                "reset": True,
            }
        )

    # ------------------------------------------------------------- window index
    def upsert_window(self, info: WindowInfo, *, active: bool | None = None) -> str:
        """Record a window from the desktop index and return its opaque id."""
        key = info.key.key()
        model_id = self._key_to_id.get(key)
        if model_id is None:
            model_id = f"win_{self._next_window:03d}"
            self._next_window += 1
            self._key_to_id[key] = model_id
            self.windows[model_id] = WindowState(model_id=model_id, key=info.key)
        state = self.windows[model_id]
        state.title = info.title or state.title
        state.app_name = info.app_name or state.app_name
        state.bounds = info.bounds or state.bounds
        state.is_on_screen = info.is_on_screen
        state.minimized = info.minimized
        state.z_index = info.z_index
        if active:
            self.active_window = model_id
        return model_id

    def window(self, model_id: str) -> WindowState:
        try:
            return self.windows[model_id]
        except KeyError:
            from .contracts import NotFound

            raise NotFound(f"unknown window {model_id!r}") from None

    def window_for_key(self, key: WindowKey) -> WindowState | None:
        model_id = self._key_to_id.get(key.key())
        return self.windows.get(model_id) if model_id else None

    def mark_window_gone(self, model_id: str, reason: str = "window closed") -> bool:
        state = self.windows.get(model_id)
        if state is None or state.status == CLOSED:
            return False
        removed = list(state.entities)
        state.gone.update(state.entities)
        state.entities = {}
        state.status = CLOSED
        state.completeness = UNAVAILABLE
        state.unavailable_reason = reason
        state.state_revision += 1
        self.desktop_revision += 1
        self._record(state, removed=removed, added=[], modified=[])
        return True

    def mark_stale(self, model_id: str, reason: str) -> None:
        state = self.windows.get(model_id)
        if state is None:
            return
        if state.status == STALE and state.unavailable_reason == reason:
            return
        state.status = STALE
        state.unavailable_reason = reason[:200]
        state.state_revision += 1
        self.desktop_revision += 1
        self._record(state, removed=[], added=[], modified=[])

    def mark_foreground(self, model_id: str | None) -> None:
        if model_id != self.active_window:
            self.active_window = model_id
            self.desktop_revision += 1

    def _record(self, state: WindowState, *, added: list[str], removed: list[str], modified: list) -> None:
        entry = {
            "window_id": state.model_id,
            "state_revision": state.state_revision,
            "desktop_revision": self.desktop_revision,
            "added": list(added),
            "removed": list(removed),
            "modified": list(modified),
        }
        state.diffs.append(entry)
        self._desktop_log.append(entry)
        self.last_changes = entry

    # ------------------------------------------------------------- observation
    def observe(self, model_id: str, obs: WindowObservation) -> dict:
        """Ingest one observation. Late/older-generation data is refused."""
        state = self.windows.get(model_id)
        if state is None:
            return {"status": "unknown_window", "reason": f"unknown window {model_id!r}"}
        window_key = obs.handle.window.key()
        if window_key != state.key.key():
            return {"status": "refused", "reason": "the observation belongs to another window"}
        if self.driver_generation is not None and obs.handle.driver_generation != self.driver_generation:
            return {"status": "stale", "reason": "the observation belongs to an older driver generation"}
        if obs.sampled_monotonic_ns and state.observed_at_ns and obs.sampled_monotonic_ns < state.observed_at_ns:
            return {"status": "stale", "reason": "an older observation arrived after a newer one"}

        if obs.completeness == UNAVAILABLE:
            # Keep the last good tree; mark it stale; do not claim empty.
            previous_status = state.status
            state.status = STALE
            state.unavailable_reason = (obs.reason or "observation unavailable")[:200]
            if previous_status != STALE:
                state.state_revision += 1
                self.desktop_revision += 1
                self._record(state, removed=[], added=[], modified=[])
            return {"status": "stale", "reason": state.unavailable_reason, "state_revision": state.state_revision}

        if obs.completeness == PARTIAL and not obs.elements and state.entities:
            # A partial read that degraded to zero rows (an unresponsive app, a
            # suspended process, a timed-out tree walk) must not look like an
            # empty window: keep the last good tree and mark it stale.
            previous_status = state.status
            state.status = STALE
            state.completeness = PARTIAL
            state.unavailable_reason = (obs.reason or "partial observation returned no elements")[:200]
            if previous_status != STALE:
                state.state_revision += 1
                self.desktop_revision += 1
                self._record(state, removed=[], added=[], modified=[])
            return {"status": "stale", "reason": state.unavailable_reason, "state_revision": state.state_revision}

        # An identical snapshot is an unchanged fast path, but only after the
        # window and generation checks above (never refresh the wrong epoch).
        if (
            obs.handle.snapshot_id is not None
            and state.snapshot is not None
            and state.snapshot.snapshot_id == obs.handle.snapshot_id
            and state.snapshot.tree_revision == obs.handle.tree_revision
            and state.status == FRESH
        ):
            state.observed_at_ns = max(state.observed_at_ns or 0, obs.sampled_monotonic_ns or 0)
            return {"status": "unchanged", "state_revision": state.state_revision}

        elements_raw = [e for e in obs.elements if isinstance(e, dict)]
        # rows may be absent; use list position as the row identity
        for pos, el in enumerate(elements_raw):
            if el.get("row") is None:
                el = dict(el)
                el["row"] = pos
                elements_raw[pos] = el
        fingerprints: list[str] = []
        for i, el in enumerate(elements_raw):
            role = str(el.get("role") or "")
            name = el.get("name")
            aid = el.get("automation_id")
            ppath = _parent_path(elements_raw, i)
            fingerprints.append(_element_fingerprint(role, aid, str(name) if name is not None else None, ppath))
        fp_counts: dict[str, int] = {}
        for fp in fingerprints:
            fp_counts[fp] = fp_counts.get(fp, 0) + 1
        old_fp_counts: dict[str, int] = {}
        for old in state.entities.values():
            old_fp_counts[old.fingerprint] = old_fp_counts.get(old.fingerprint, 0) + 1
        old_by_fp: dict[str, EntityRecord] = {}
        for old in state.entities.values():
            if old_fp_counts.get(old.fingerprint) == 1:
                old_by_fp[old.fingerprint] = old

        # Decide reuse first (unique fingerprints only), then assign ids in
        # row order so parents resolve to stable ids as well.
        index_to_id: dict[int, str] = {}
        used_ids: set[str] = set()
        for i, _el in enumerate(elements_raw):
            fp = fingerprints[i]
            ambiguous = fp_counts.get(fp, 0) > 1
            reuse = old_by_fp.get(fp) if not ambiguous else None
            if reuse is not None and reuse.entity_id not in used_ids:
                entity_id = reuse.entity_id
                used_ids.add(entity_id)
            else:
                entity_id = f"el_{self._next_entity:03d}"
                self._next_entity += 1
            index_to_id[i] = entity_id
        row_to_index = {el.get("row"): i for i, el in enumerate(elements_raw) if isinstance(el.get("row"), int)}
        new_entities: dict[str, EntityRecord] = {}
        for i, el in enumerate(elements_raw):
            fp = fingerprints[i]
            ambiguous = fp_counts.get(fp, 0) > 1
            entity_id = index_to_id[i]
            parent_row = el.get("parent_row")
            parent_entity = index_to_id.get(row_to_index[parent_row]) if parent_row in row_to_index else None
            secure = bool(el.get("secure")) or looks_password_field(el)
            value = None if secure else el.get("value")
            frame = el.get("frame")
            if isinstance(frame, (list, tuple)) and len(frame) == 4:
                frame = tuple(int(v) for v in frame)
            elif not isinstance(frame, tuple):
                frame = None
            rec = EntityRecord(
                entity_id=entity_id,
                window_id=model_id,
                row=el.get("row") if isinstance(el.get("row"), int) else None,
                element_token=el.get("element_token") if isinstance(el.get("element_token"), str) else None,
                role=str(el.get("role") or ""),
                name=str(el.get("name")) if el.get("name") is not None else None,
                automation_id=el.get("automation_id") if isinstance(el.get("automation_id"), str) else None,
                parent_row=parent_row if isinstance(parent_row, int) else None,
                parent_entity_id=parent_entity,
                parent_path=_parent_path(elements_raw, i),
                depth=el.get("depth") if isinstance(el.get("depth"), int) else None,
                actions=[str(a) for a in (el.get("actions") or []) if isinstance(a, str)],
                enabled=el.get("enabled") if isinstance(el.get("enabled"), bool) else None,
                selected=el.get("selected") if isinstance(el.get("selected"), bool) else None,
                value=value if isinstance(value, str) else None,
                secure=secure,
                frame=frame if isinstance(frame, tuple) else None,
                fingerprint=fp,
                ambiguous=ambiguous,
                extra={
                    k: el.get(k)
                    for k in ("checked", "expanded", "toggle_state", "layer")
                    if el.get(k) is not None
                },
            )
            new_entities[entity_id] = rec

        old_entities = state.entities
        added = [eid for eid in new_entities if eid not in old_entities]
        removed = [eid for eid in old_entities if eid not in new_entities]
        modified: list[dict] = []
        for eid, rec in new_entities.items():
            old = old_entities.get(eid)
            if old is not None:
                fields = _changed_fields(old, rec)
                if fields:
                    modified.append({"entity_id": eid, "fields": fields})

        previous_status = state.status
        previous_completeness = state.completeness
        state.entities = new_entities
        for eid in removed:
            state.gone[eid] = old_entities[eid]
        state.snapshot = obs.handle
        state.observed_at_ns = obs.sampled_monotonic_ns or time.monotonic_ns()
        state.completeness = obs.completeness
        state.source = obs.source
        state.status = FRESH
        state.unavailable_reason = None
        if obs.window_title:
            state.title = obs.window_title
        if obs.app_name:
            state.app_name = obs.app_name
        if obs.bounds:
            state.bounds = obs.bounds

        changed = (
            bool(added or removed or modified)
            or previous_status != FRESH
            or previous_completeness != obs.completeness
        )
        if changed:
            state.state_revision += 1
            self.desktop_revision += 1
            self._record(state, added=added, removed=removed, modified=modified)
            return {
                "status": "changed",
                "state_revision": state.state_revision,
                "added": added,
                "removed": removed,
                "modified": modified,
            }
        return {"status": "unchanged", "state_revision": state.state_revision}

    # ----------------------------------------------------------------- lookup
    def resolve_entity(self, entity_id: str) -> dict:
        """Resolve a long-lived entity id against the CURRENT state."""
        for state in self.windows.values():
            rec = state.entities.get(entity_id)
            if rec is None:
                continue
            if state.status != FRESH:
                return {
                    "status": "stale",
                    "reason": f"window {state.model_id} is {state.status}",
                    "record": rec,
                    "window_id": state.model_id,
                    "window": state,
                }
            if rec.ambiguous:
                return {
                    "status": "ambiguous",
                    "reason": "more than one element matches this identity",
                    "record": rec,
                    "window_id": state.model_id,
                    "window": state,
                }
            return {"status": "found", "record": rec, "window_id": state.model_id, "window": state}
        for state in self.windows.values():
            gone = state.gone.get(entity_id)
            if gone is not None:
                return {"status": "gone", "reason": "the element is no longer in the window", "record": gone, "window_id": state.model_id}
        return {"status": "gone", "reason": "unknown entity", "record": None, "window_id": None}

    def find(
        self,
        window_id: str,
        *,
        role: str | None = None,
        name: str | None = None,
        parent: str | None = None,
        limit: int = 20,
    ) -> dict:
        state = self.window(window_id)
        role_l = role.casefold() if isinstance(role, str) and role.strip() else None
        name_l = name.casefold() if isinstance(name, str) and name.strip() else None
        parent_l = parent.casefold() if isinstance(parent, str) and parent.strip() else None

        def match(rec: EntityRecord, *, exact: bool) -> bool:
            if role_l and rec.role.casefold() != role_l:
                return False
            if name_l:
                rec_name = (rec.name or "").casefold()
                if exact and rec_name != name_l:
                    return False
                if not exact and name_l not in rec_name:
                    return False
            if parent_l and parent_l not in rec.parent_path.casefold():
                return False
            return True

        hits = [r for r in state.entities.values() if match(r, exact=True)]
        if name_l and not hits:
            hits = [r for r in state.entities.values() if match(r, exact=False)]
        hits = hits[: max(1, min(int(limit), 50))]
        return {
            "status": "ok" if hits else "none",
            "window_id": window_id,
            "state_revision": state.state_revision,
            "window_status": state.status,
            "ambiguous": len(hits) > 1,
            "candidates": [r.as_view(include_value=False) for r in hits],
        }

    def changes_since(self, since_revision: int, *, window_id: str | None = None) -> dict:
        """Changes since a revision. With a window_id the revision is that
        window's state_revision; otherwise the global desktop_revision."""
        if window_id is not None:
            state = self.window(window_id)
            if since_revision > state.state_revision:
                return {"status": "resync_required", "reason": "a newer revision was asked for than exists"}
            if state.diffs and since_revision < state.diffs[0]["state_revision"] - 1:
                return {"status": "resync_required", "reason": "the change history is too short for this revision"}
            entries = [dict(d) for d in state.diffs if d["state_revision"] > since_revision]
            if not entries and since_revision < state.state_revision:
                return {"status": "resync_required", "reason": "the change history was cleared"}
            return {"status": "ok", "from_revision": since_revision, "to_revision": state.state_revision, "changes": entries}
        if since_revision > self.desktop_revision:
            return {"status": "resync_required", "reason": "a newer revision was asked for than exists"}
        log = list(self._desktop_log)
        if log and since_revision < log[0]["desktop_revision"] - 1:
            return {"status": "resync_required", "reason": "the change history is too short for this revision"}
        entries = [dict(d) for d in log if d["desktop_revision"] > since_revision]
        if not entries and since_revision < self.desktop_revision:
            return {"status": "resync_required", "reason": "the change history was cleared"}
        return {"status": "ok", "from_revision": since_revision, "to_revision": self.desktop_revision, "changes": entries}

    # ------------------------------------------------------------- projection
    def project(
        self,
        *,
        window_id: str | None = None,
        task_id: str | None = None,
        task_revision: int | None = None,
        query: str | None = None,
        limit: int = DEFAULT_CONTROL_LIMIT,
        cursor: int | None = None,
        include_values: bool = True,
    ) -> dict:
        """The model-visible ``aivela.desktop.v2`` snapshot (never pixels)."""
        target = window_id or self.active_window
        if target is None and self.windows:
            target = next(iter(self.windows))
        windows = [state.index_view() for state in self.windows.values()]
        out: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "desktop_revision": self.desktop_revision,
            "scope_generation": self.scope_generation,
            "active_window": self.active_window,
            "windows": windows,
            "capabilities": {"visual_fallback": "unavailable"},
        }
        task_view: dict[str, Any] | None = None
        if target is not None and target in self.windows:
            state = self.windows[target]
            records = list(state.entities.values())
            if query:
                q = str(query).casefold()[:120]
                records = [
                    r
                    for r in records
                    if q in (r.name or "").casefold()
                    or q in r.role.casefold()
                    or q in r.parent_path.casefold()
                ]
            total = len(records)
            lim = max(1, min(int(limit or DEFAULT_CONTROL_LIMIT), 200))
            start = max(0, int(cursor or 0))
            page = records[start : start + lim]
            controls = [r.as_view(include_value=include_values) for r in page]
            task_view = {
                "task_id": task_id,
                "task_revision": task_revision,
                "window_id": target,
                "window_status": state.status,
                "state_revision": state.state_revision,
                "complete": state.complete,
                "completeness": state.completeness,
                "total_elements": total,
                "returned_elements": len(controls),
                "truncated": start + len(page) < total or not state.complete,
                "next_cursor": str(start + len(page)) if start + len(page) < total else None,
                "controls": controls,
            }
        out["task_view"] = task_view
        if self.last_changes is not None:
            out["changes"] = {
                "from_revision": max(0, self.desktop_revision - 1),
                "to_revision": self.desktop_revision,
                "window_id": self.last_changes.get("window_id"),
                "added": self.last_changes.get("added", []),
                "removed": self.last_changes.get("removed", []),
                "modified": [m.get("entity_id") if isinstance(m, dict) else m for m in self.last_changes.get("modified", [])],
            }
        return out

    def window_index(self) -> list[dict]:
        return [s.index_view() for s in self.windows.values()]


__all__ = ["DesktopRegistry", "EntityRecord", "WindowState", "DEFAULT_CONTROL_LIMIT", "DEFAULT_MAX_DIFFS"]
