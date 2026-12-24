"""Visual region detection: local OCR text regions now, OmniParser v3 hook later.

The MIT-licensed OmniParser v3 ``icon_detect_v3`` detector + Florence-2
captioner are the planned icon/glyph detector; their weights are not bundled
or downloaded here (HuggingFace was unreachable and the models are large), so
``omniparser_v3_status()`` reports honest unavailability and this round's real
visual fallback covers text-bearing custom-drawn controls through local OCR
only. Icon-only/no-text controls are explicitly not claimed.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Protocol

from .ocr import OcrEngine, OcrLine


@dataclass(frozen=True)
class VisualRegion:
    region_id: str
    kind: str
    label: str
    bbox: tuple[int, int, int, int]  # global physical px x, y, w, h
    confidence: float
    source: str
    sensitive: bool = False
    semantic_names: tuple[str, ...] = ()
    coordinate_space: str = "global_physical_px"

    def as_dict(self) -> dict:
        return {
            "region_id": self.region_id,
            "kind": self.kind,
            "label": self.label,
            "bbox": {"x": self.bbox[0], "y": self.bbox[1], "w": self.bbox[2], "h": self.bbox[3]},
            "confidence": round(float(self.confidence), 3),
            "source": self.source,
            "sensitive": bool(self.sensitive),
            "semantic_names": list(self.semantic_names),
            "coordinate_space": self.coordinate_space,
        }


class RegionDetector(Protocol):
    name: str

    def detect(self, image: Any, *, origin: tuple[int, int] = (0, 0), max_regions: int = 40) -> list[VisualRegion]: ...


class OcrRegionDetector:
    """Turns local OCR lines into candidate visual marks (text regions)."""

    name = "ocr-text"

    def __init__(self, ocr: OcrEngine, *, max_regions: int = 40):
        self.ocr = ocr
        self.max_regions = max(1, int(max_regions))

    def available(self) -> bool:
        return self.ocr.available()

    def detect(self, image: Any, *, origin: tuple[int, int] = (0, 0), max_regions: int | None = None) -> list[VisualRegion]:
        limit = self.max_regions if max_regions is None else max(1, int(max_regions))
        lines: Iterable[OcrLine] = self.ocr.recognize(image, origin=origin, max_lines=limit)
        out: list[VisualRegion] = []
        for i, line in enumerate(lines, start=1):
            if len(out) >= limit:
                break
            label = "[redacted]" if line.sensitive else line.text
            names = () if line.sensitive else tuple(part for part in line.text.casefold().split(" ") if part)
            out.append(
                VisualRegion(
                    region_id=f"ocr_{i}",
                    kind="text",
                    label=label,
                    bbox=tuple(int(v) for v in line.bbox),  # type: ignore[arg-type]
                    confidence=float(line.confidence),
                    source=self.name,
                    sensitive=bool(line.sensitive),
                    semantic_names=names,
                    coordinate_space=line.coordinate_space,
                )
            )
        return out


def omniparser_v3_status() -> dict:
    """Honest status of the planned MIT OmniParser v3 icon detector."""
    return {
        "available": False,
        "name": "OmniParser icon_detect_v3 (MIT) + Florence-2 captioner",
        "reason": "weights/adapter not installed; icon-only or no-text custom-drawn controls are not supported yet",
        "policy": "only the MIT icon_detect_v3 detector is allowed; the older AGPL icon_detect must never be used",
    }


def detect_regions(
    image: Any,
    ocr_engine: OcrEngine,
    *,
    origin: tuple[int, int] = (0, 0),
    max_regions: int = 40,
) -> list[VisualRegion]:
    regions = OcrRegionDetector(ocr_engine, max_regions=max_regions).detect(
        image, origin=origin, max_regions=max_regions
    )
    for r in regions:
        if r.coordinate_space != "global_physical_px":
            raise ValueError("visual regions must be in global_physical_px")
    return regions


__all__ = [
    "OcrRegionDetector",
    "RegionDetector",
    "VisualRegion",
    "detect_regions",
    "omniparser_v3_status",
]
