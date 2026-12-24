"""Authorized, minimal-region screen capture for the visual fallback.

Only a caller-supplied window region is captured (never a full-desktop grab
by default), and only when the trusted Gateway has confirmed the user's
explicit visual-fallback authorization. Raw pixels stay in memory for the
OCR/fusion pass; metadata (bounds, size, DPI scale, content hash) may be
journaled, never the image itself. Black/protected frames (capture-excluded
or DRM windows) are rejected rather than acted on.
"""
from __future__ import annotations

import hashlib
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

from .coords import Bounds


class CaptureError(RuntimeError):
    """Capture failed or produced an unusable frame."""


class CaptureDenied(CaptureError):
    """Visual capture was not explicitly authorized."""


MAX_PIXELS = 8_000_000
MIN_REGION = 8


def physical_dpi_scale() -> float:
    """Physical pixels per DIP for the current process/system (Windows)."""
    if sys.platform != "win32":
        return 1.0
    try:
        import ctypes

        try:
            shcore = ctypes.windll.shcore
            shcore.GetDpiForMonitor.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
            dpi_x = ctypes.c_uint(96)
            dpi_y = ctypes.c_uint(96)
            # MDT_EFFECTIVE_DPI = 0; monitor handle 0 is not valid, so prefer GetDpiForSystem.
            del shcore, dpi_x, dpi_y
        except Exception:  # noqa: BLE001
            pass
        user32 = ctypes.windll.user32
        try:
            get_dpi = getattr(user32, "GetDpiForSystem", None)
            if callable(get_dpi):
                get_dpi.restype = ctypes.c_uint
                dpi = int(get_dpi())
                if dpi > 0:
                    return round(float(dpi) / 96.0, 4)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
    return 1.0


def _virtual_screen_bounds() -> tuple[int, int, int, int] | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        user32 = ctypes.windll.user32
        x = int(user32.GetSystemMetrics(76))   # SM_XVIRTUALSCREEN
        y = int(user32.GetSystemMetrics(77))   # SM_YVIRTUALSCREEN
        w = int(user32.GetSystemMetrics(78))   # SM_CXVIRTUALSCREEN
        h = int(user32.GetSystemMetrics(79))   # SM_CYVIRTUALSCREEN
        if w > 0 and h > 0:
            return (x, y, w, h)
    except Exception:  # noqa: BLE001
        pass
    return None


@dataclass(frozen=True)
class CaptureMetadata:
    bounds: tuple[int, int, int, int]
    width: int
    height: int
    coordinate_space: str
    dpi_scale: float
    captured_at_ms: float
    sha256: str

    def as_dict(self) -> dict:
        return {
            "bounds": list(self.bounds),
            "width": self.width,
            "height": self.height,
            "coordinate_space": self.coordinate_space,
            "dpi_scale": self.dpi_scale,
            "captured_at_ms": round(self.captured_at_ms, 1),
            "sha256": self.sha256,
        }


@dataclass
class CaptureResult:
    image: Any  # PIL.Image.Image, in memory only
    metadata: CaptureMetadata


def _image_sha256(image: Any) -> str:
    try:
        raw = image.convert("RGB").tobytes()
    except Exception:  # noqa: BLE001
        raw = bytes(getattr(image, "tobytes", lambda: b"")())
    return hashlib.sha256(raw).hexdigest()


def _is_blank_frame(image: Any) -> bool:
    try:
        from PIL import ImageStat

        gray = image.convert("L")
        stat = ImageStat.Stat(gray)
        mean = float(stat.mean[0]) if stat.mean else 0.0
        stddev = float(stat.stddev[0]) if stat.stddev else 0.0
        return stddev < 0.8 and (mean < 4.0 or mean > 251.0)
    except Exception:  # noqa: BLE001
        return False


class ScreenCapture:
    """Region capture backed by a local grabber (PIL ImageGrab by default)."""

    def __init__(
        self,
        *,
        max_pixels: int = MAX_PIXELS,
        min_region: int = MIN_REGION,
        grab: Callable[[tuple[int, int, int, int]], Any] | None = None,
        dpi_scale: float | None = None,
    ):
        self.max_pixels = int(max_pixels)
        self.min_region = int(min_region)
        self._grab = grab
        self._dpi_scale = dpi_scale

    def _default_grab(self, rect: tuple[int, int, int, int]) -> Any:
        from PIL import ImageGrab

        return ImageGrab.grab(bbox=rect, all_screens=True)

    def capture_region(self, bounds: Any, *, authorized: bool = False) -> CaptureResult:
        if authorized is not True:
            raise CaptureDenied("visual capture requires explicit user authorization")
        try:
            b = Bounds.from_tuple(bounds)
        except ValueError as exc:
            raise CaptureError(f"invalid capture bounds: {exc}") from exc
        if b.w < self.min_region or b.h < self.min_region:
            raise CaptureError("capture region is too small")
        if b.area > self.max_pixels:
            raise CaptureError("capture region exceeds the pixel budget")
        virtual = _virtual_screen_bounds()
        if virtual is not None:
            vx, vy, vw, vh = virtual
            if b.x < vx or b.y < vy or b.right > vx + vw or b.bottom > vy + vh:
                raise CaptureError("capture region is outside the virtual screen")
        rect = (b.x, b.y, b.right, b.bottom)
        grabber = self._grab or self._default_grab
        try:
            image = grabber(rect)
        except Exception as exc:  # noqa: BLE001
            raise CaptureError(f"screen capture failed: {type(exc).__name__}: {exc}"[:200]) from exc
        if image is None or int(getattr(image, "width", 0) or getattr(image, "size", (0, 0))[0]) <= 0:
            raise CaptureError("screen capture returned no image")
        width, height = image.size
        if width != b.w or height != b.h:
            raise CaptureError(
                f"capture size {width}x{height} does not match requested region {b.w}x{b.h} (DPI mismatch?)"
            )
        if _is_blank_frame(image):
            raise CaptureError("capture appears black or capture-excluded; refusing to act on it")
        scale = float(self._dpi_scale) if self._dpi_scale is not None else physical_dpi_scale()
        meta = CaptureMetadata(
            bounds=b.as_tuple(),
            width=int(width),
            height=int(height),
            coordinate_space="global_physical_px",
            dpi_scale=scale,
            captured_at_ms=time.monotonic() * 1000.0,
            sha256=_image_sha256(image),
        )
        return CaptureResult(image=image, metadata=meta)


__all__ = [
    "CaptureDenied",
    "CaptureError",
    "CaptureMetadata",
    "CaptureResult",
    "MAX_PIXELS",
    "MIN_REGION",
    "ScreenCapture",
    "physical_dpi_scale",
]
