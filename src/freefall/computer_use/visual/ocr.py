"""Local OCR adapter for the visual fallback (RapidOCR, Apache-2.0).

RapidOCR runs PP-OCRv4 ONNX detection/recognition locally (bundled models in
the wheel); nothing is uploaded. Sensitive labels (passwords, verification
codes, payment/card fields) are redacted at this boundary: the text never
leaves OCR as a readable string, only the box/confidence/sensitive flag.
"""
from __future__ import annotations

import importlib.metadata
import importlib.util
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

# Labels whose text must never be exposed to the model/journal/evidence.
SENSITIVE_TEXT_RE = re.compile(
    r"password|passcode|passwd|pass\s*word|secret|one[-\s]?time|otp|cvv|cvc|"
    r"密码|口令|验证码|校验码|支付密码|银行卡|卡号|信用卡|安全码",
    re.IGNORECASE,
)
MASK = "[redacted]"


@dataclass(frozen=True)
class OcrLine:
    text: str
    bbox: tuple[int, int, int, int]  # global physical px x, y, w, h
    confidence: float
    sensitive: bool = False
    coordinate_space: str = "global_physical_px"

    def as_dict(self) -> dict:
        return {
            "text": self.text,
            "bbox": {"x": self.bbox[0], "y": self.bbox[1], "w": self.bbox[2], "h": self.bbox[3]},
            "confidence": round(float(self.confidence), 3),
            "sensitive": bool(self.sensitive),
            "coordinate_space": self.coordinate_space,
        }


class OcrEngine(Protocol):
    name: str

    def available(self) -> bool: ...
    def describe(self) -> dict: ...
    def recognize(self, image: Any, *, origin: tuple[int, int] = (0, 0), max_lines: int = 80) -> list[OcrLine]: ...


def _clean_text(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:200]


def _box_to_bbox(box: Any) -> tuple[int, int, int, int] | None:
    try:
        pts = [(float(p[0]), float(p[1])) for p in box]
        if not pts:
            return None
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, y0 = min(xs), min(ys)
        x1, y1 = max(xs), max(ys)
        return (int(round(x0)), int(round(y0)), max(1, int(round(x1 - x0))), max(1, int(round(y1 - y0))))
    except Exception:  # noqa: BLE001
        return None


class RapidOcrEngine:
    """Local PP-OCRv4 det+cls+rec through rapidocr-onnxruntime."""

    name = "rapidocr-onnxruntime"

    def __init__(self, *, min_confidence: float = 0.5, max_lines: int = 80, engine: Any = None):
        self.min_confidence = max(0.0, min(1.0, float(min_confidence)))
        self.max_lines = max(1, int(max_lines))
        self._engine = engine

    def available(self) -> bool:
        return self._engine is not None or importlib.util.find_spec("rapidocr_onnxruntime") is not None

    def describe(self) -> dict:
        version = None
        license_name = None
        models: list[str] = []
        try:
            version = importlib.metadata.version("rapidocr-onnxruntime")
            meta = importlib.metadata.metadata("rapidocr-onnxruntime")
            license_name = meta.get("License")
        except Exception:  # noqa: BLE001
            pass
        try:
            root = Path(__import__("rapidocr_onnxruntime").__file__).parent / "models"
            models = sorted(p.name for p in root.glob("*.onnx"))
        except Exception:  # noqa: BLE001
            pass
        return {
            "engine": self.name,
            "available": self.available(),
            "version": version,
            "license": license_name or "Apache-2.0",
            "models": models,
            "models_license_note": "PP-OCRv4 ONNX models bundled in rapidocr-onnxruntime; derived from PaddleOCR (Apache-2.0); verify before redistribution",
            "cloud_upload": False,
            "sensitive_redaction": True,
            "min_confidence": self.min_confidence,
        }

    def _get_engine(self):
        if self._engine is None:
            from rapidocr_onnxruntime import RapidOCR

            self._engine = RapidOCR()
        return self._engine

    def recognize(self, image: Any, *, origin: tuple[int, int] = (0, 0), max_lines: int | None = None) -> list[OcrLine]:
        import numpy as np

        rgb = image.convert("RGB") if hasattr(image, "convert") else image
        arr = np.asarray(rgb)
        width, height = int(rgb.width), int(rgb.height)
        ox, oy = int(origin[0]), int(origin[1])
        try:
            result, _elapse = self._get_engine()(arr)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"OCR failed: {type(exc).__name__}: {exc}"[:200]) from exc
        limit = self.max_lines if max_lines is None else max(1, int(max_lines))
        lines: list[OcrLine] = []
        for item in result or []:
            try:
                box, text, score = item[0], item[1], float(item[2])
            except Exception:  # noqa: BLE001
                continue
            if score < self.min_confidence:
                continue
            cleaned = _clean_text(text)
            if not cleaned:
                continue
            bbox = _box_to_bbox(box)
            if bbox is None:
                continue
            lx, ly, lw, lh = bbox
            # Clamp to the captured image before shifting into global physical px.
            x0 = max(0, min(width, lx))
            y0 = max(0, min(height, ly))
            x1 = max(0, min(width, lx + lw))
            y1 = max(0, min(height, ly + lh))
            if x1 - x0 < 2 or y1 - y0 < 2:
                continue
            sensitive = bool(SENSITIVE_TEXT_RE.search(cleaned))
            lines.append(
                OcrLine(
                    text=MASK if sensitive else cleaned,
                    bbox=(x0 + ox, y0 + oy, x1 - x0, y1 - y0),
                    confidence=score,
                    sensitive=sensitive,
                )
            )
            if len(lines) >= limit:
                break
        return lines


def local_ocr_capabilities() -> dict:
    """Read-only probe for docs/probe output (no image is processed)."""
    info = RapidOcrEngine().describe()
    try:
        import onnxruntime  # noqa: F401

        info["onnxruntime"] = True
    except Exception:  # noqa: BLE001
        info["onnxruntime"] = False
    return info


__all__ = [
    "MASK",
    "OcrEngine",
    "OcrLine",
    "RapidOcrEngine",
    "SENSITIVE_TEXT_RE",
    "local_ocr_capabilities",
]
