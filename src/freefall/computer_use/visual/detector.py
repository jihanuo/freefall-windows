"""Visual region detection: local OCR text regions + optional MIT OmniParser v3.

``OcrRegionDetector`` turns local OCR lines into text regions. The optional
``OmniParserV3Detector`` (see ``icon_detector.py``) runs the MIT-licensed
``icon_detect_v3`` interactable-region detector when verified local weights
and the TorchScript runtime are present; its weights are not bundled in the
repo. ``omniparser_v3_status()`` reports honest availability (weights, runtime,
license/provenance, and whether the Florence-2 captioner is installed). Icon
detection is opt-in: callers pass an ``icon_detector`` to ``detect_regions`` or
call the detector directly, and without verified weights the older OCR-only
behavior is unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Protocol

from .icon_detector import OmniParserV3Detector, detector_status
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


def omniparser_v3_status(model_path: Any = None, *, verify_sha256: bool = True) -> dict:
    """Honest status of the MIT OmniParser v3 detector (weights/runtime/license).

    Reads the local weight file metadata only (SHA-256 is cached by mtime) and
    never downloads anything or runs inference.
    """
    return detector_status(model_path, verify_sha256=verify_sha256)


def detect_regions(
    image: Any,
    ocr_engine: OcrEngine,
    *,
    origin: tuple[int, int] = (0, 0),
    max_regions: int = 40,
    icon_detector: RegionDetector | None = None,
) -> list[VisualRegion]:
    """OCR text regions plus optional icon regions, bounded and validated.

    ``icon_detector`` is opt-in (default ``None`` keeps the OCR-only behavior).
    Its regions are appended after OCR regions up to ``max_regions`` total.
    """
    limit = max(1, int(max_regions))
    regions = OcrRegionDetector(ocr_engine, max_regions=limit).detect(
        image, origin=origin, max_regions=limit
    )
    if icon_detector is not None and len(regions) < limit:
        remaining = limit - len(regions)
        icons = icon_detector.detect(image, origin=origin, max_regions=remaining)
        regions.extend(list(icons)[:remaining])
    for r in regions:
        if r.coordinate_space != "global_physical_px":
            raise ValueError("visual regions must be in global_physical_px")
    return regions


__all__ = [
    "OcrRegionDetector",
    "OmniParserV3Detector",
    "RegionDetector",
    "VisualRegion",
    "detect_regions",
    "omniparser_v3_status",
]
