"""Set-of-Marks overlay and bounded mark list for visual fallback."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .coords import Bounds, iou
from .detector import VisualRegion

MAX_MARKS = 30
REDACTED_LABEL = "[redacted]"


@dataclass(frozen=True)
class VisualMark:
    mark_id: str
    region_id: str
    label: str
    bbox: tuple[int, int, int, int]  # global physical px x, y, w, h
    source: str
    kind: str
    confidence: float
    sensitive: bool = False
    capture_revision: int = 0
    coordinate_space: str = "global_physical_px"

    def as_dict(self) -> dict:
        return {
            "mark_id": self.mark_id,
            "region_id": self.region_id,
            "label": self.label,
            "bbox": {"x": self.bbox[0], "y": self.bbox[1], "w": self.bbox[2], "h": self.bbox[3]},
            "coordinate_space": self.coordinate_space,
            "source": self.source,
            "kind": self.kind,
            "confidence": round(float(self.confidence), 3),
            "sensitive": bool(self.sensitive),
            "capture_revision": int(self.capture_revision),
        }

    @property
    def center(self) -> tuple[int, int]:
        return Bounds.from_tuple(self.bbox).center


def _valid_bbox(bbox: Any) -> bool:
    try:
        b = Bounds.from_tuple(bbox)
        return b.w >= 2 and b.h >= 2
    except ValueError:
        return False


def dedupe_regions(regions: Iterable[VisualRegion], *, max_iou: float = 0.85) -> list[VisualRegion]:
    """Drop near-duplicate boxes, keeping the highest-confidence candidate."""
    ordered = sorted((r for r in regions if _valid_bbox(r.bbox)), key=lambda r: -float(r.confidence))
    kept: list[VisualRegion] = []
    for region in ordered:
        if any(iou(region.bbox, other.bbox) >= max_iou for other in kept):
            continue
        kept.append(region)
    return kept


def build_marks(
    regions: Iterable[VisualRegion],
    *,
    revision: int = 0,
    max_marks: int = MAX_MARKS,
) -> list[VisualMark]:
    """Bounded, deterministic Set-of-Marks numbering (top-to-bottom, left-to-right)."""
    unique = dedupe_regions(regions)
    unique.sort(key=lambda r: (int(r.bbox[1]), int(r.bbox[0]), -float(r.confidence)))
    limit = max(1, min(int(max_marks), 100))
    marks: list[VisualMark] = []
    for i, region in enumerate(unique[:limit], start=1):
        sensitive = bool(region.sensitive)
        label = REDACTED_LABEL if sensitive else str(region.label)[:80]
        marks.append(
            VisualMark(
                mark_id=f"m{i}",
                region_id=region.region_id,
                label=label,
                bbox=tuple(int(v) for v in region.bbox),  # type: ignore[arg-type]
                source=region.source,
                kind=region.kind,
                confidence=float(region.confidence),
                sensitive=sensitive,
                capture_revision=int(revision),
            )
        )
    return marks


def render_marks(image: Any, marks: Iterable[VisualMark], *, origin: tuple[int, int] = (0, 0)) -> Any:
    """Return a copy of the image with numbered Set-of-Marks boxes drawn.

    Sensitive labels are never drawn; only their mark number is shown.
    """
    from PIL import ImageDraw

    overlay = image.convert("RGB").copy()
    draw = ImageDraw.Draw(overlay)
    ox, oy = int(origin[0]), int(origin[1])
    for mark in marks:
        b = Bounds.from_tuple(mark.bbox)
        x0, y0 = b.x - ox, b.y - oy
        x1, y1 = x0 + b.w, y0 + b.h
        color = (220, 70, 70) if mark.sensitive else (20, 160, 150)
        draw.rectangle([x0, y0, x1, y1], outline=color, width=2)
        label = mark.mark_id if mark.sensitive else f"{mark.mark_id} {mark.label[:18]}"
        text_w = max(14, 7 * len(label) + 6)
        ty = max(0, y0 - 14)
        draw.rectangle([x0, ty, min(overlay.width, x0 + text_w), ty + 13], fill=color)
        draw.text((x0 + 2, ty), label, fill=(255, 255, 255))
    return overlay


__all__ = [
    "MAX_MARKS",
    "REDACTED_LABEL",
    "VisualMark",
    "build_marks",
    "dedupe_regions",
    "render_marks",
]
