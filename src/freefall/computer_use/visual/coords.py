"""Explicit coordinate-space conversion for the visual fallback pipeline.

Five spaces are kept distinct and never mixed silently: global physical
pixels, global DIP, window viewport (pixels relative to the captured window
region), document-logical and browser-viewport. Conversion requires an
explicit origin / DPI scale / transform; missing inputs raise ValueError.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

COORDINATE_SPACES = (
    "global_physical_px",
    "global_dip",
    "window_viewport",
    "document_logical",
    "browser_viewport",
)


@dataclass(frozen=True)
class Bounds:
    x: int
    y: int
    w: int
    h: int

    def __post_init__(self) -> None:
        for name in ("x", "y", "w", "h"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError(f"bounds.{name} must be an integer")
        if self.w < 0 or self.h < 0:
            raise ValueError("bounds width/height must be non-negative")

    @classmethod
    def from_xywh(cls, x: Any, y: Any, w: Any, h: Any) -> "Bounds":
        return cls(int(round(x)), int(round(y)), int(round(w)), int(round(h)))

    @classmethod
    def from_tuple(cls, value: Any) -> "Bounds":
        if isinstance(value, Bounds):
            return value
        if not isinstance(value, (list, tuple)) or len(value) != 4:
            raise ValueError("bounds must be x, y, w, h")
        return cls.from_xywh(value[0], value[1], value[2], value[3])

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.w, self.h)

    def as_dict(self) -> dict:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}

    @property
    def right(self) -> int:
        return self.x + self.w

    @property
    def bottom(self) -> int:
        return self.y + self.h

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + self.w // 2, self.y + self.h // 2)

    @property
    def area(self) -> int:
        return max(0, self.w) * max(0, self.h)


def _require_space(space: str) -> str:
    if space not in COORDINATE_SPACES:
        raise ValueError(f"unknown coordinate space: {space!r}")
    return space


def to_global_physical(
    bounds: Any,
    source_space: str,
    *,
    window_bounds: Any = None,
    dpi_scale: float | None = None,
    transform: Callable[[Bounds, str, str], Any] | None = None,
) -> Bounds:
    """Convert bounds from ``source_space`` to global physical pixels.

    - global_physical_px: identity.
    - global_dip: requires an explicit ``dpi_scale`` (physical = dip * scale).
    - window_viewport / browser_viewport: requires ``window_bounds`` (global
      physical px origin of the captured window/viewport).
    - document_logical: requires an explicit ``transform`` callable.
    """
    b = Bounds.from_tuple(bounds)
    space = _require_space(source_space)
    if space == "global_physical_px":
        return b
    if space == "global_dip":
        if dpi_scale is None or isinstance(dpi_scale, bool) or float(dpi_scale) <= 0:
            raise ValueError("converting global_dip needs an explicit positive dpi_scale")
        s = float(dpi_scale)
        return Bounds.from_xywh(round(b.x * s), round(b.y * s), round(b.w * s), round(b.h * s))
    if space in ("window_viewport", "browser_viewport"):
        if window_bounds is None:
            raise ValueError(f"converting {space} needs window_bounds")
        origin = Bounds.from_tuple(window_bounds)
        return Bounds(b.x + origin.x, b.y + origin.y, b.w, b.h)
    if space == "document_logical":
        if not callable(transform):
            raise ValueError("converting document_logical needs an explicit transform")
        out = transform(b, space, "global_physical_px")
        if not isinstance(out, (Bounds, list, tuple)):
            raise ValueError("transform must return bounds")
        return Bounds.from_tuple(out)
    raise ValueError(f"unsupported conversion from {space}")


def to_window_viewport(bounds: Any, window_bounds: Any) -> Bounds:
    """Global physical px -> window-viewport px (relative to captured window)."""
    b = Bounds.from_tuple(bounds)
    origin = Bounds.from_tuple(window_bounds)
    return Bounds(b.x - origin.x, b.y - origin.y, b.w, b.h)


def point_in_bounds(point: tuple[int, int], bounds: Any, *, margin: int = 0) -> bool:
    x, y = int(point[0]), int(point[1])
    b = Bounds.from_tuple(bounds)
    return (b.x - margin) <= x < (b.right + margin) and (b.y - margin) <= y < (b.bottom + margin)


def clamp_bounds(bounds: Any, container: Any) -> Bounds:
    b = Bounds.from_tuple(bounds)
    c = Bounds.from_tuple(container)
    x0 = max(b.x, c.x)
    y0 = max(b.y, c.y)
    x1 = min(b.right, c.right)
    y1 = min(b.bottom, c.bottom)
    if x1 <= x0 or y1 <= y0:
        return Bounds(x0, y0, 0, 0)
    return Bounds(x0, y0, x1 - x0, y1 - y0)


def iou(a: Any, b: Any) -> float:
    """Intersection-over-union of two boxes (0.0..1.0)."""
    try:
        ba, bb = Bounds.from_tuple(a), Bounds.from_tuple(b)
    except ValueError:
        return 0.0
    x0 = max(ba.x, bb.x)
    y0 = max(ba.y, bb.y)
    x1 = min(ba.right, bb.right)
    y1 = min(ba.bottom, bb.bottom)
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    if inter <= 0:
        return 0.0
    union = ba.area + bb.area - inter
    return float(inter) / float(union) if union > 0 else 0.0


__all__ = [
    "Bounds",
    "COORDINATE_SPACES",
    "clamp_bounds",
    "iou",
    "point_in_bounds",
    "to_global_physical",
    "to_window_viewport",
]
