"""V3 WP3 — continuous context projection and contextual reference resolver.

Extends the existing desktop registry/presentation model instead of creating a
second world model. Each observation is versioned and source-tagged:
selection, pointer, focus, recent annotation, recent entity or explicit
reference. Coordinate spaces are kept explicit and are never mixed.

Resolution rules (V3 guide section 6.2):

1. An explicit selection usually beats mouse hover for deictic references
   ("这个公式", "this").
2. A recent annotation wins when the utterance refers to it ("刚才标出的").
3. Semantic matching + time validity/revision select among the rest; pointer
   is a fallback, then focus.
4. Conflicting candidates ask for clarification; expired/invalidated/older
   revision targets return stale/reobserve and are never resolved by fixed
   coordinates.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Iterable

CONTEXT_SCHEMA_VERSION = 1
COORDINATE_SPACES = (
    "global_physical_px",
    "global_dip",
    "window_viewport",
    "document_logical",
    "browser_viewport",
)
SOURCES = ("selection", "pointer", "focus", "recent_annotation", "recent_entity", "explicit")
STATUSES = ("resolved", "clarify", "stale", "reobserve", "not_found")
DEFAULT_TTL_MS = 4000

_DEICTIC = ("这个", "那个", "它", "这条", "此项", "this", "that", "it", "selected", "selection")
_RECENT_ANNOTATION = ("刚才标", "刚刚标", "标出的", "标注", "highlighted", "marked", "that annotation", "刚才指")


@dataclass(frozen=True)
class Observation:
    entity_id: str
    window_id: str
    source: str = "explicit"
    revision: int = 0
    observed_at_ms: float = 0.0
    valid_until_ms: float | None = None
    bounds: dict | None = None
    coordinate_space: str = "global_physical_px"
    app: str = ""
    document_id: str = ""
    navigation_id: str = ""
    semantic_names: tuple[str, ...] = ()
    sensitivity: str = "normal"
    visible: bool = True
    invalidated: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        if self.source not in SOURCES:
            raise ValueError(f"unknown observation source: {self.source!r}")
        if self.coordinate_space not in COORDINATE_SPACES:
            raise ValueError(f"unknown coordinate space: {self.coordinate_space!r}")

    def as_candidate(self) -> dict:
        return {
            "entity_id": self.entity_id,
            "window_id": self.window_id,
            "source": self.source,
            "revision": int(self.revision),
            "observed_at_ms": float(self.observed_at_ms),
            "bounds": dict(self.bounds) if isinstance(self.bounds, dict) else None,
            "coordinate_space": self.coordinate_space,
            "app": self.app,
            "document_id": self.document_id,
            "navigation_id": self.navigation_id,
            "visible": bool(self.visible and not self.invalidated),
            "sensitivity": self.sensitivity,
        }


@dataclass(frozen=True)
class ContextAnchor:
    """Interaction anchor captured when the user starts asking / presses talk."""

    captured_at_ms: float
    window_id: str | None
    selection: tuple[dict, ...] = ()
    pointer: dict | None = None
    focus: dict | None = None
    annotations: tuple[dict, ...] = ()
    candidates: tuple[dict, ...] = ()


@dataclass(frozen=True)
class ResolvedReference:
    reference: str
    status: str
    candidates: tuple[dict, ...] = ()
    chosen: dict | None = None
    reason: str = ""
    schema_version: int = CONTEXT_SCHEMA_VERSION

    def as_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "reference": self.reference,
            "status": self.status,
            "candidates": [dict(c) for c in self.candidates],
            "chosen": dict(self.chosen) if self.chosen else None,
            "reason": self.reason,
        }


def project_bounds(bounds: dict | None, source_space: str, target_space: str, transform: Any = None) -> dict | None:
    """Convert bounds only with an explicit transform; never mix spaces silently."""
    if bounds is None:
        return None
    if source_space not in COORDINATE_SPACES or target_space not in COORDINATE_SPACES:
        raise ValueError("unknown coordinate space")
    if source_space == target_space:
        return dict(bounds)
    if transform is None or not callable(transform):
        raise ValueError(f"cannot convert {source_space} to {target_space} without an explicit transform")
    out = transform(dict(bounds), source_space, target_space)
    if not isinstance(out, dict):
        raise ValueError("transform must return a bounds dict")
    return out


class ContextProjection:
    """Versioned observations + anchors + invalidation (one runtime generation).

    A single entity can be observed from several sources at the same time
    (selection, pointer, focus); the source is part of the observation key so a
    focus event never overwrites the user's selection.
    """

    _SOURCE_PRIORITY = ("selection", "recent_annotation", "pointer", "focus", "recent_entity", "explicit")

    def __init__(self, *, ttl_ms: int = DEFAULT_TTL_MS):
        self.ttl_ms = max(100, int(ttl_ms))
        self._obs: dict[tuple[str, str], Observation] = {}
        self._invalidated: set[str] = set()
        self._anchors: list[ContextAnchor] = []
        self._synced_registry: set[str] = set()
        self._office_docs: dict[str, str] = {}
        self.invalidations: list[dict] = []

    def clear(self) -> None:
        self._obs.clear()
        self._invalidated.clear()
        self._synced_registry.clear()
        self._office_docs.clear()

    # ------------------------------------------------------------- updates
    def update(self, observation: Observation) -> bool:
        """Accept a newer observation; older revisions never overwrite newer state."""
        eid = observation.entity_id
        if observation.invalidated:
            self._drop_entity(eid)
            self._invalidated.add(eid)
            self.invalidations.append({"entity_id": eid, "reason": observation.reason or "invalidated"})
            return True
        key = (eid, observation.source)
        old = self._obs.get(key)
        if old is not None and observation.revision < old.revision and old.window_id == observation.window_id:
            return False
        self._invalidated.discard(eid)
        self._obs[key] = observation
        return True

    def _drop_entity(self, entity_id: str) -> bool:
        keys = [k for k in self._obs if k[0] == entity_id]
        for k in keys:
            self._obs.pop(k, None)
        return bool(keys)

    def remove(self, entity_id: str, reason: str = "removed") -> None:
        if self._drop_entity(entity_id) or entity_id:
            self._invalidated.add(entity_id)
            self.invalidations.append({"entity_id": entity_id, "reason": reason})

    def invalidate_window(self, window_id: str, reason: str = "window destroyed") -> list[str]:
        out = sorted({eid for eid, _ in self._obs if self._obs[(eid, _)].window_id == window_id})
        for eid in out:
            self._drop_entity(eid)
            self._invalidated.add(eid)
            self.invalidations.append({"entity_id": eid, "window_id": window_id, "reason": reason})
        return out

    def invalidate_document(self, window_id: str, document_id: str | None = None, reason: str = "document switched") -> list[str]:
        out = sorted({eid for (eid, _), o in list(self._obs.items())
                      if o.window_id == window_id and (document_id is None or o.document_id == document_id)})
        for eid in out:
            self._drop_entity(eid)
            self._invalidated.add(eid)
            self.invalidations.append({"entity_id": eid, "window_id": window_id, "reason": reason})
        return out

    def note_navigation(self, window_id: str, navigation_id: str, reason: str = "navigation changed") -> list[str]:
        out = sorted({eid for (eid, _), o in list(self._obs.items())
                      if o.window_id == window_id and o.navigation_id and o.navigation_id != navigation_id})
        for eid in out:
            self._drop_entity(eid)
            self._invalidated.add(eid)
            self.invalidations.append({"entity_id": eid, "window_id": window_id, "reason": reason})
        return out

    def _is_fresh(self, obs: Observation, now_ms: float) -> bool:
        if obs.invalidated or not obs.visible:
            return False
        # Document-logical observations (Office ranges/paragraphs) have no
        # screen rectangle; their validity is the explicit TTL only.
        if obs.bounds is None and not (obs.coordinate_space == "document_logical" and obs.valid_until_ms is not None):
            return False
        if obs.valid_until_ms is not None and now_ms > obs.valid_until_ms:
            return False
        if obs.valid_until_ms is None and now_ms - obs.observed_at_ms > self.ttl_ms:
            return False
        return True

    def observations(self, now_ms: float | None = None, *, include_stale: bool = False) -> list[Observation]:
        now = time.monotonic() * 1000.0 if now_ms is None else float(now_ms)
        vals = list(self._obs.values())
        if include_stale:
            return vals
        return [o for o in vals if self._is_fresh(o, now)]

    def _by_entity(self, fresh: Iterable[Observation]) -> dict[str, Observation]:
        best: dict[str, Observation] = {}
        for o in fresh:
            old = best.get(o.entity_id)
            if old is None or self._SOURCE_PRIORITY.index(o.source) < self._SOURCE_PRIORITY.index(old.source):
                best[o.entity_id] = o
        return best

    # ------------------------------------------------------------- registry
    def sync_registry(
        self,
        env: Any,
        *,
        active_window: str | None = None,
        selection_entity_id: str | None = None,
        pointer_entity_id: str | None = None,
        focus_entity_id: str | None = None,
        annotations: Iterable[dict] | None = None,
        now_ms: float | None = None,
        max_entities: int = 200,
    ) -> int:
        """Project fresh DesktopRegistry/window states into observations.

        Reads the existing registry (``env.windows`` with ``status == 'fresh'``),
        never a second world model. Secure/password-like entities are omitted
        (sensitivity 'secret'). Window status changes to stale/closed/gone
        invalidate the projections previously synced for that window.
        """
        now = time.monotonic() * 1000.0 if now_ms is None else float(now_ms)
        windows = getattr(env, "windows", {}) or {}
        # Selection/pointer/focus/annotation anchors are replacements: a moved
        # selection must not leave the previous selection candidate fresh.
        for key in list(self._obs):
            eid, src = key
            if eid in self._synced_registry and src in ("selection", "pointer", "focus", "recent_annotation"):
                self._obs.pop(key, None)
        current_eids: set[str] = set()
        added = 0
        for wid, state in list(windows.items()):
            if active_window is not None and wid != active_window:
                continue
            if str(getattr(state, "status", "")) != "fresh":
                continue
            app = str(getattr(state, "app_name", "") or "")
            title = str(getattr(state, "title", "") or "")
            doc_id = f"{app}:{title}" if (app or title) else str(wid)
            revision = int(getattr(state, "state_revision", 0) or 0)
            entities = getattr(state, "entities", {}) or {}
            for eid, rec in list(entities.items()):
                if added >= max_entities:
                    break
                if bool(getattr(rec, "secure", False)):
                    continue  # never project password-like values/bounds into context
                frame = getattr(rec, "frame", None)
                if not isinstance(frame, (list, tuple)) or len(frame) != 4:
                    continue
                base = {
                    "entity_id": str(eid),
                    "window_id": str(wid),
                    "revision": revision,
                    "observed_at_ms": now,
                    "valid_until_ms": now + self.ttl_ms,
                    "bounds": dict(zip("xywh", (int(round(float(v))) for v in frame))),
                    "coordinate_space": "global_physical_px",
                    "app": app,
                    "document_id": doc_id,
                    "navigation_id": "",
                    "semantic_names": tuple(
                        n for n in (str(getattr(rec, "name", "") or ""), str(getattr(rec, "role", "") or ""),
                                    str(getattr(rec, "automation_id", "") or ""), str(eid)) if n
                    ),
                    "sensitivity": "normal",
                    "visible": bool(frame[2] > 0 and frame[3] > 0),
                    "invalidated": False,
                    "reason": "",
                }
                sources = {"recent_entity"}
                if selection_entity_id == eid:
                    sources.add("selection")
                if pointer_entity_id == eid:
                    sources.add("pointer")
                if focus_entity_id == eid:
                    sources.add("focus")
                for src in sources:
                    self.update(Observation(source=src, **base))
                    added += 1
                    current_eids.add(str(eid))
        for ann in annotations or ():
            eid = ann.get("entity_id") if isinstance(ann, dict) else None
            if not isinstance(eid, str) or not eid:
                continue
            existing = self._by_entity([o for o in self._obs.values() if o.entity_id == eid and self._is_fresh(o, now)])
            base_obs = existing.get(eid)
            if base_obs is None:
                continue
            bounds = ann.get("rect") if isinstance(ann.get("rect"), dict) else base_obs.bounds
            obs = Observation(
                entity_id=eid,
                window_id=str(ann.get("window_id") or base_obs.window_id),
                source="recent_annotation",
                revision=int(ann.get("state_revision") if ann.get("state_revision") is not None else base_obs.revision),
                observed_at_ms=now,
                valid_until_ms=now + self.ttl_ms,
                bounds=dict(bounds) if isinstance(bounds, dict) else base_obs.bounds,
                coordinate_space=str(ann.get("coordinate_space") or base_obs.coordinate_space),
                app=base_obs.app,
                document_id=base_obs.document_id,
                navigation_id=base_obs.navigation_id,
                semantic_names=base_obs.semantic_names,
                sensitivity=base_obs.sensitivity,
                visible=bool(ann.get("visible", True)),
            )
            self.update(obs)
            current_eids.add(eid)
        # Invalidate entities that were synced from the registry but are no
        # longer fresh/present (window destroyed, stale, document switch).
        vanished = self._synced_registry - current_eids
        for eid in sorted(vanished):
            self.remove(eid, "registry observation no longer fresh")
        self._synced_registry = current_eids
        return added

    # --------------------------------------------------------------- office
    def sync_office(
        self,
        *,
        app: str,
        payload: dict,
        op: str = "",
        window_id: str | None = None,
        now_ms: float | None = None,
    ) -> int:
        """Project an Office adapter read into document/selection observations.

        Excel/Word content has no global screen rectangle from COM, so these
        observations live in the explicit ``document_logical`` coordinate space
        with no bounds and a bounded TTL. A different document identity
        invalidates the previous office projection for that app; a newer
        revision replaces the selection source in place. Refused/stale read
        payloads never project.
        """
        if not isinstance(payload, dict) or payload.get("status") in ("refused", "stale", "failed", "unknown"):
            return 0
        if app not in ("excel", "word"):
            return 0
        now = time.monotonic() * 1000.0 if now_ms is None else float(now_ms)
        identity = str(payload.get("identity") or payload.get("path") or payload.get("name") or f"{app}:active")
        name = str(payload.get("name") or "")
        if not name:
            name = identity.replace("\\", "/").rsplit("/", 1)[-1][:120]
        doc_id = f"{app}:{name or identity[:80]}"
        previous = self._office_docs.get(app)
        if previous is not None and previous != doc_id:
            for eid in sorted({eid for eid, _ in self._obs if eid.startswith(f"office:{app}:")}):
                if self._obs.get((eid, "selection")) is not None or self._obs.get((eid, "focus")) is not None:
                    self._drop_entity(eid)
                    self._invalidated.add(eid)
                    self.invalidations.append({"entity_id": eid, "app": app, "reason": "document switched"})
        revision = int(payload.get("revision") or 0)
        sel_entity = f"office:{app}:selection"
        doc_entity = f"office:{app}:document"
        current = self._obs.get((sel_entity, "selection")) or self._obs.get((doc_entity, "focus"))
        if previous == doc_id and current is not None and revision < current.revision and op != "summary":
            return 0
        self._office_docs[app] = doc_id
        valid_until = now + self.ttl_ms
        added = 0
        doc_obs = Observation(
            entity_id=doc_entity,
            window_id=str(window_id or doc_entity),
            source="focus",
            revision=revision,
            observed_at_ms=now,
            valid_until_ms=valid_until,
            bounds=None,
            coordinate_space="document_logical",
            app=app,
            document_id=doc_id,
            semantic_names=tuple(
                x for x in (app, "excel" if app == "excel" else "word", "document",
                            "workbook" if app == "excel" else "doc", name) if x
            ),
            visible=True,
        )
        self.update(doc_obs)
        added += 1
        selection = payload.get("selection") if isinstance(payload.get("selection"), dict) else None
        if app == "excel":
            if selection is None and isinstance(payload.get("address"), str):
                selection = payload
            if selection is None and op in ("read_selection", "summary") and payload.get("values") is not None:
                selection = payload
        else:
            if selection is None and (op == "read_selection" or isinstance(payload.get("text"), str)):
                selection = payload
        if selection is not None:
            names = [app, "selection", "选区", "selected"]
            if app == "excel":
                sheet = str(selection.get("sheet") or "")
                address = str(selection.get("address") or "")
                names.extend(x for x in (sheet, address, "cell", "单元格", "range", "区域") if x)
                has_formula = selection.get("has_formula")
                if isinstance(has_formula, list):
                    try:
                        flat = any(bool(cell) for row in has_formula for cell in (row if isinstance(row, list) else [row]))
                    except Exception:  # noqa: BLE001
                        flat = False
                    if flat:
                        names.extend(("formula", "公式"))
            elif isinstance(selection.get("text"), str) and selection.get("text").strip():
                names.extend(("text", "paragraph", "段落", "文本"))
            sel_obs = Observation(
                entity_id=sel_entity,
                window_id=str(window_id or doc_entity),
                source="selection",
                revision=revision,
                observed_at_ms=now,
                valid_until_ms=valid_until,
                bounds=None,
                coordinate_space="document_logical",
                app=app,
                document_id=doc_id,
                semantic_names=tuple(names),
                visible=True,
            )
            self.update(sel_obs)
            added += 1
        elif op == "read_selection" and any(eid == sel_entity for eid, _ in self._obs):
            self.remove(sel_entity, "selection empty")
        return added

    # --------------------------------------------------------------- anchor
    def capture_anchor(self, *, now_ms: float | None = None, window_id: str | None = None,
                       annotations: Iterable[dict] | None = None) -> ContextAnchor:
        now = time.monotonic() * 1000.0 if now_ms is None else float(now_ms)
        fresh = self.observations(now)
        if window_id is not None:
            fresh = [o for o in fresh if o.window_id == window_id]
        candidates = tuple(o.as_candidate() for o in fresh)
        selection = tuple(o.as_candidate() for o in fresh if o.source == "selection")
        pointer = next((o.as_candidate() for o in fresh if o.source == "pointer"), None)
        focus = next((o.as_candidate() for o in fresh if o.source == "focus"), None)
        annots = tuple(dict(a) for a in (annotations or ()))
        anchor = ContextAnchor(
            captured_at_ms=now, window_id=window_id, selection=selection, pointer=pointer,
            focus=focus, annotations=annots, candidates=candidates,
        )
        self._anchors.append(anchor)
        self._anchors = self._anchors[-16:]
        return anchor

    # -------------------------------------------------------------- resolve
    def resolve(self, reference: str, *, now_ms: float | None = None, anchor: ContextAnchor | None = None,
                active_window: str | None = None, current_revisions: dict[str, int] | None = None,
                annotations: Iterable[dict] | None = None) -> ResolvedReference:
        """Resolve a spoken/typed reference to an entity candidate."""
        now = time.monotonic() * 1000.0 if now_ms is None else float(now_ms)
        ref = " ".join(str(reference or "").split())
        low = ref.casefold()
        if anchor is None and self._anchors:
            anchor = self._anchors[-1]
        if active_window is None and anchor is not None:
            active_window = anchor.window_id
        raw_obs = list(self._obs.values())
        fresh_obs = [o for o in raw_obs if self._is_fresh(o, now)]
        fresh_by_id = self._by_entity(fresh_obs)
        stale_ids = {o.entity_id for o in raw_obs if not self._is_fresh(o, now)}
        stale_ids |= {eid for eid in self._invalidated if eid not in fresh_by_id}

        def cand(o: Observation) -> dict:
            return o.as_candidate()

        def stale_or_missing(extra: str = "") -> ResolvedReference:
            candidates = tuple(cand(o) for o in raw_obs if o.entity_id in stale_ids)[:8]
            if stale_ids or self._invalidated:
                return ResolvedReference(ref, "stale", candidates, None, extra or "the referenced observation is stale or invalidated; re-observe")
            return ResolvedReference(ref, "reobserve", (), None, extra or "no fresh observation; re-observe before acting")

        # Explicit entity id always resolves first (if fresh).
        target = fresh_by_id.get(ref) or fresh_by_id.get(next((eid for eid in fresh_by_id if eid.casefold() == low), ""))
        if target is not None:
            if active_window is not None and target.window_id != active_window and target.source != "explicit":
                return ResolvedReference(ref, "stale", (cand(target),), None, "the entity is in an inactive window")
            if current_revisions is not None and target.entity_id in current_revisions and int(current_revisions[target.entity_id]) != int(target.revision):
                return ResolvedReference(ref, "reobserve", (cand(target),), None, "entity revision changed; re-observe")
            return ResolvedReference(ref, "resolved", (cand(target),), cand(target), "explicit entity id")

        # Selection beats hover for deictic references.
        deictic = not ref or any(w in low for w in _DEICTIC)
        wants_annotation = any(w in low for w in _RECENT_ANNOTATION)
        anns = list(annotations or (anchor.annotations if anchor is not None else ()))
        if wants_annotation:
            ordered = sorted(anns, key=lambda a: float(a.get("seq") or 0), reverse=True)
            for a in ordered:
                eid = a.get("entity_id")
                if isinstance(eid, str) and eid in fresh_by_id:
                    o = fresh_by_id[eid]
                    if active_window is not None and o.window_id != active_window:
                        return ResolvedReference(ref, "stale", (cand(o),), None, "the annotation target is in an inactive window")
                    return ResolvedReference(ref, "resolved", (cand(o),), cand(o), "recent annotation")
            if any(a.get("entity_id") for a in anns):
                return stale_or_missing("the recent annotation target is no longer fresh")

        if deictic and anchor is not None:
            for sc in anchor.selection:
                eid = sc.get("entity_id")
                o = fresh_by_id.get(eid)
                if o is not None:
                    if active_window is not None and o.window_id != active_window:
                        continue
                    if o.visible and (current_revisions is None or int(current_revisions.get(eid, o.revision)) == int(sc.get("revision", o.revision))):
                        return ResolvedReference(ref, "resolved", (cand(o),), cand(o), "selection")
                    return ResolvedReference(ref, "reobserve", (cand(o),), None, "selection target changed; re-observe")
            ptr = anchor.pointer or {}
            eid = ptr.get("entity_id")
            if isinstance(eid, str):
                o = fresh_by_id.get(eid)
                if o is not None and (active_window is None or o.window_id == active_window):
                    return ResolvedReference(ref, "resolved", (cand(o),), cand(o), "pointer")
                if eid in stale_ids:
                    return stale_or_missing("the pointed target is stale")
            foc = anchor.focus or {}
            eid = foc.get("entity_id")
            if isinstance(eid, str) and eid in fresh_by_id:
                o = fresh_by_id[eid]
                if active_window is None or o.window_id == active_window:
                    return ResolvedReference(ref, "resolved", (cand(o),), cand(o), "focus")

        # Window isolation: observations from another window never resolve as
        # the active target (unless explicitly named above).
        out_of_window = [o for o in fresh_obs if active_window is not None and o.window_id != active_window
                         and o.source != "explicit"]
        scope = [o for o in fresh_by_id.values()
                 if active_window is None or o.window_id == active_window]

        terms = [t for t in low.replace("，", " ").replace(",", " ").split() if len(t) >= 2]
        if ref:
            terms.append(low)
        scored: list[tuple[int, Observation]] = []
        for o in scope:
            names = [n.casefold() for n in (o.semantic_names + ((o.entity_id,) if o.entity_id else ()))]
            if o.app:
                names.append(o.app.casefold())
            score = 0
            for term in terms:
                if any(term == n for n in names):
                    score = max(score, 3)
                elif any(term in n or n in term for n in names if n):
                    score = max(score, 2)
            if score:
                scored.append((score, o))
        if scored:
            scored.sort(key=lambda p: (-p[0], p[1].observed_at_ms * -1, p[1].entity_id))
            top = scored[0][0]
            winners = [o for s, o in scored if s == top]
            if len(winners) > 1:
                return ResolvedReference(ref, "clarify", tuple(cand(o) for o in winners[:8]), None,
                                         "multiple matching entities; ask the user to choose")
            o = winners[0]
            if current_revisions is not None and o.entity_id in current_revisions and int(current_revisions[o.entity_id]) != int(o.revision):
                return ResolvedReference(ref, "reobserve", (cand(o),), None, "entity revision changed; re-observe")
            return ResolvedReference(ref, "resolved", (cand(o),), cand(o), "semantic match")

        if deictic:
            if anchor is not None and (anchor.selection or anchor.pointer or anchor.focus):
                return stale_or_missing("the anchored target is no longer fresh")
            return ResolvedReference(ref, "clarify", tuple(cand(o) for o in scope[:8]), None,
                                     "no selection, pointer or focus anchor; ask the user to select or name the target")
        if out_of_window:
            return ResolvedReference(ref, "stale", tuple(cand(o) for o in out_of_window[:8]), None,
                                     "target is in another window than the active one")
        if stale_ids:
            return stale_or_missing()
        if self._invalidated and any(tok and tok in iid.casefold() for iid in self._invalidated for tok in terms):
            return ResolvedReference(ref, "stale", (), None, "target was invalidated; re-observe")
        return ResolvedReference(ref, "not_found", (), None, "no matching entity")


__all__ = [
    "CONTEXT_SCHEMA_VERSION",
    "COORDINATE_SPACES",
    "ContextAnchor",
    "ContextProjection",
    "DEFAULT_TTL_MS",
    "Observation",
    "ResolvedReference",
    "STATUSES",
    "SOURCES",
    "project_bounds",
]
