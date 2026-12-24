"""V3 visual fallback package (authorized capture, OCR, marks, fusion, click)."""
from .capture import (
    CaptureDenied,
    CaptureError,
    CaptureMetadata,
    CaptureResult,
    ScreenCapture,
    physical_dpi_scale,
)
from .coords import (
    Bounds,
    COORDINATE_SPACES,
    clamp_bounds,
    iou,
    point_in_bounds,
    to_global_physical,
    to_window_viewport,
)
from .detector import (
    OcrRegionDetector,
    VisualRegion,
    detect_regions,
    omniparser_v3_status,
)
from .executor import (
    VisualExecutorError,
    VisualPolicyError,
    VisualStaleError,
    Win32VisualExecutor,
    ensure_dpi_awareness,
)
from .fallback import VisualCaptureSession, VisualFallback, VisualUnavailableError
from .fusion import FusedCandidate, fuse_structured_and_visual
from .marks import VisualMark, build_marks, dedupe_regions, render_marks
from .ocr import OcrLine, RapidOcrEngine, local_ocr_capabilities

__all__ = [
    "Bounds",
    "COORDINATE_SPACES",
    "CaptureDenied",
    "CaptureError",
    "CaptureMetadata",
    "CaptureResult",
    "FusedCandidate",
    "OcrLine",
    "OcrRegionDetector",
    "RapidOcrEngine",
    "ScreenCapture",
    "VisualCaptureSession",
    "VisualExecutorError",
    "VisualFallback",
    "VisualMark",
    "VisualPolicyError",
    "VisualRegion",
    "VisualStaleError",
    "VisualUnavailableError",
    "Win32VisualExecutor",
    "build_marks",
    "clamp_bounds",
    "dedupe_regions",
    "detect_regions",
    "ensure_dpi_awareness",
    "fuse_structured_and_visual",
    "iou",
    "local_ocr_capabilities",
    "omniparser_v3_status",
    "physical_dpi_scale",
    "point_in_bounds",
    "render_marks",
    "to_global_physical",
    "to_window_viewport",
]
