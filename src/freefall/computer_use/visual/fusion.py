"""Fuse structured entities (L1) with visual marks (L3): structured wins.

- Structured entities are always emitted as structured candidates; a visual
  mark overlapping one is only attached as supporting evidence (``mark_id``).
- Marks with no structured match become visual-only candidates; sensitive
  marks keep their redacted label and require confirmation/refusal at action
  time.
- When two marks fit one structured entity almost equally, the structured
  candidate is marked ``ambiguous`` and no mark is auto-attached (never guess).
- Secure structured entities are never included and their values are never
  read.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .coords import Bounds, iou, point_in_bounds
from .marks import VisualMark


@dataclass(frozen=True)
class FusedCandidate:
    target_id: str
    source: str  # structured | visual
    match: str   # structured | matched | visual
    label: str
    bbox: tuple[int, int, int, int]
    confidence: float
    entity_id: str | None = None
    mark_id: str | None = None
    role: str | None = None
    actions: tuple[str, ...] = ()
    sensitive: bool = False
    ambiguous: bool = False
    coordinate_space: str = "global_physical_px"

    def as_dict(self) -> dict:
        return {
            "target_id": self.target_id,
            "source": self.source,
            "match": self.match,
            "label": self.label,
            "bbox": {"x": self.bbox[0], "y": self.bbox[1], "w": self.bbox[2], "h": self.bbox[3]},
            "coordinate_space": self.coordinate_space,
            "confidence": round(float(self.confidence), 3),
            "entity_id": self.entity_id,
            "mark_id": self.mark_id,
            "role": self.role,
            "actions": list(self.actions),
            "sensitive": bool(self.sensitive),
            "ambiguous": bool(self.ambiguous),
        }


def _entity_fields(entity: Any) -> dict | None:
    if isinstance(entity, dict):
        return entity
    if isinstance(entity, (str, bytes)):
        return None
    if hasattr(entity, "entity_id"):
        return {
            "entity_id": getattr(entity, "entity_id", None),
            "name": getattr(entity, "name", "") or "",
            "role": getattr(entity, "role", "") or "",
            "frame": getattr(entity, "frame", None),
            "actions": tuple(getattr(entity, "actions", ()) or ()),
            "secure": bool(getattr(entity, "secure", False)),
        }
    return None


def _valid_bbox(value: Any) -> tuple[int, int, int, int] | None:
    if not isinstance(value, (list, tuple, Bounds)) or (isinstance(value, (list, tuple)) and len(value) != 4):
        return None
    try:
        b = Bounds.from_tuple(value)
    except ValueError:
        return None
    if b.w < 2 or b.h < 2:
        return None
    return b.as_tuple()


def _mark_entity_score(mark: VisualMark, name: str, frame: tuple[int, int, int, int]) -> float:
    overlap = iou(mark.bbox, frame)
    if overlap > 0:
        return overlap
    # A text mark whose box sits inside the control but does not overlap the
    # whole control (e.g. label inside a large custom-drawn button).
    try:
        if point_in_bounds(mark.center, frame) and not mark.sensitive and name:
            label = mark.label.casefold().strip()
            if label and (label in name.casefold() or name.casefold() in label):
                return 0.3
    except ValueError:
        pass
    return 0.0


def fuse_structured_and_visual(
    entities: Iterable[Any],
    marks: Iterable[VisualMark],
    *,
    min_iou: float = 0.35,
) -> list[FusedCandidate]:
    mark_list = list(marks)
    matched_mark_ids: set[str] = set()
    out: list[FusedCandidate] = []
    for raw in entities:
        ent = _entity_fields(raw)
        if ent is None or ent.get("secure"):
            continue
        entity_id = ent.get("entity_id")
        frame = _valid_bbox(ent.get("frame") if ent.get("frame") is not None else ent.get("bounds"))
        if not isinstance(entity_id, str) or not entity_id or frame is None:
            continue
        name = str(ent.get("name") or ent.get("role") or "control")[:80]
        actions = tuple(str(a) for a in (ent.get("actions") or ()))[:12]
        scored = sorted(
            ((_mark_entity_score(m, name, frame), m) for m in mark_list),
            key=lambda pair: -pair[0],
        )
        scored = [(score, m) for score, m in scored if score >= min_iou or score >= 0.3]
        # A containment/name match (0.3) only counts when exact text relation holds.
        if scored:
            best_score, best_mark = scored[0]
            ambiguous = len(scored) > 1 and scored[1][0] >= best_score - 0.05 and scored[1][1].mark_id != best_mark.mark_id
            if not ambiguous:
                matched_mark_ids.add(best_mark.mark_id)
                out.append(
                    FusedCandidate(
                        target_id=entity_id,
                        source="structured",
                        match="matched",
                        label=name,
                        bbox=frame,
                        confidence=1.0,
                        entity_id=entity_id,
                        mark_id=best_mark.mark_id,
                        role=str(ent.get("role") or "") or None,
                        actions=actions,
                        sensitive=False,
                        ambiguous=False,
                    )
                )
            else:
                out.append(
                    FusedCandidate(
                        target_id=entity_id,
                        source="structured",
                        match="structured",
                        label=name,
                        bbox=frame,
                        confidence=1.0,
                        entity_id=entity_id,
                        mark_id=None,
                        role=str(ent.get("role") or "") or None,
                        actions=actions,
                        sensitive=False,
                        ambiguous=True,
                    )
                )
        else:
            out.append(
                FusedCandidate(
                    target_id=entity_id,
                    source="structured",
                    match="structured",
                    label=name,
                    bbox=frame,
                    confidence=1.0,
                    entity_id=entity_id,
                    mark_id=None,
                    role=str(ent.get("role") or "") or None,
                    actions=actions,
                    sensitive=False,
                    ambiguous=False,
                )
            )
    for mark in mark_list:
        if mark.mark_id in matched_mark_ids:
            continue
        out.append(
            FusedCandidate(
                target_id=mark.mark_id,
                source="visual",
                match="visual",
                label=mark.label,
                bbox=mark.bbox,
                confidence=mark.confidence,
                entity_id=None,
                mark_id=mark.mark_id,
                role=None,
                actions=("visual_click",),
                sensitive=mark.sensitive,
                ambiguous=False,
            )
        )
    return out


__all__ = ["FusedCandidate", "fuse_structured_and_visual"]
