"""Optional MIT-licensed OmniParser v3 ``icon_detect_v3`` detector.

Upstream provenance (verified 2026-12-24 against the published model card and
the per-folder LICENSE file):

* Model repo: ``microsoft/OmniParser-v2.0``, folder ``icon_detect_v3``.
* Files: ``icon_detect_v3/LICENSE`` (1073 bytes, MIT, sha256
  ``646f8936b8ddcd14e13e578ff6857e368780b0d1a4f6066bee89211923a373e2``) and
  ``icon_detect_v3/model.pt`` (281182680 bytes, sha256
  ``11c6cbb77f22569fab22d86c76407a83ec81ab89dbfe28279854822d6e3fb00c``).
* The model card states that ``icon_detect_v3`` is a YOLOv9-E detector finetuned
  from the MIT-licensed MultimediaTechLab/YOLO implementation and released
  under **MIT**; the older YOLOv8-based ``icon_detect`` is **AGPL-3.0** and is
  never used or downloaded by this project.
* The optional ``icon_caption`` Florence-2 captioner is also MIT; see
  ``florence_captioner.py`` for pinned hashes and provenance. When its verified
  local files and runtime deps (torch + transformers) are present, the
  detector lazily attaches it as the captioner; otherwise regions keep the
  generic ``"icon"`` label. A caller may still inject any callable.

Weights are **not** bundled in the repository. They are looked up (in order) at
``$AIVELA_OMNIPARSER_V3_MODEL``, ``$AIVELA_OMNIPARSER_V3_DIR/model.pt``, or
``~/.cache/aivela/omniparser/icon_detect_v3/model.pt`` and are only accepted
when the size and SHA-256 match the pinned upstream values above. Inference
runs the self-contained TorchScript module on CPU through ``torch`` (no
``ultralytics``/AGPL code at runtime).
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import os
import threading
from pathlib import Path
from typing import Any, Callable, Sequence

from .florence_captioner import (
    Florence2Captioner,
    captioner_status as _florence_captioner_status,
    is_sensitive_caption,
)
from .ocr import MASK

REPO_ID = "microsoft/OmniParser-v2.0"
MODEL_SUBDIR = "icon_detect_v3"
MODEL_FILENAME = "model.pt"
MODEL_LICENSE = "MIT"
MODEL_LICENSE_SHA256 = "646f8936b8ddcd14e13e578ff6857e368780b0d1a4f6066bee89211923a373e2"
MODEL_SHA256 = "11c6cbb77f22569fab22d86c76407a83ec81ab89dbfe28279854822d6e3fb00c"
MODEL_SIZE_BYTES = 281182680
MODEL_REVISION = "0a399aea63dca4d5b4223c5b4b2973e3d8ecaba4"

MODEL_URLS = (
    "https://www.modelscope.cn/api/v1/models/microsoft/OmniParser-v2.0/repo"
    "?Revision=master&FilePath=icon_detect_v3/model.pt",
    "https://hf-mirror.com/microsoft/OmniParser-v2.0/resolve/main/icon_detect_v3/model.pt",
    "https://huggingface.co/microsoft/OmniParser-v2.0/resolve/main/icon_detect_v3/model.pt",
)
LICENSE_URLS = (
    "https://www.modelscope.cn/api/v1/models/microsoft/OmniParser-v2.0/repo"
    "?Revision=master&FilePath=icon_detect_v3%2FLICENSE",
    "https://hf-mirror.com/microsoft/OmniParser-v2.0/resolve/main/icon_detect_v3/LICENSE",
)

ENV_MODEL_PATH = "AIVELA_OMNIPARSER_V3_MODEL"
ENV_MODEL_DIR = "AIVELA_OMNIPARSER_V3_DIR"

IMGSZ = 1280
STRIDES = (8, 16, 32)
PAD_COLOR = (114, 114, 114)
DEFAULT_CONF_THRESHOLD = 0.05
DEFAULT_IOU_THRESHOLD = 0.45

CAPTIONER_NAME = "icon_caption (Florence-2 base, MIT)"
CAPTIONER_SIZE_BYTES = 1083916964
CAPTIONER_SHA256 = "01b934b0fe2d07b181e2d07752f16ae27c9d0ea88ddffe13a9a003aa9680f233"

POLICY = (
    "only the MIT icon_detect_v3 detector is allowed; "
    "the older AGPL icon_detect must never be used"
)

_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_HASH_LOCK = threading.Lock()


def default_model_path() -> Path:
    return Path.home() / ".cache" / "aivela" / "omniparser" / MODEL_SUBDIR / MODEL_FILENAME


def resolve_model_path(model_path: str | os.PathLike[str] | None = None) -> Path:
    if model_path is not None and str(model_path).strip():
        return Path(model_path).expanduser()
    env_path = os.environ.get(ENV_MODEL_PATH, "").strip()
    if env_path:
        return Path(env_path).expanduser()
    env_dir = os.environ.get(ENV_MODEL_DIR, "").strip()
    if env_dir:
        return Path(env_dir).expanduser() / MODEL_FILENAME
    return default_model_path()


def _sha256_cached(path: Path) -> str:
    st = path.stat()
    key = (str(path.resolve()), int(st.st_size), int(st.st_mtime_ns))
    with _HASH_LOCK:
        cached = _HASH_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    with _HASH_LOCK:
        _HASH_CACHE[key] = value
    return value


def model_weights_status(
    model_path: str | os.PathLike[str] | None = None,
    *,
    verify_sha256: bool = True,
) -> dict:
    """Check the local weight file; never accepts an unverified real model."""
    path = resolve_model_path(model_path)
    present = path.is_file()
    size = path.stat().st_size if present else None
    size_ok = bool(present and size == MODEL_SIZE_BYTES)
    if not present:
        sha256 = None
        sha256_ok = False
    elif verify_sha256:
        sha256 = _sha256_cached(path) if size_ok else None
        sha256_ok = bool(size_ok and sha256 == MODEL_SHA256)
    else:
        # Only for injected-callable unit tests; real inference keeps the
        # default verify_sha256=True and checks both size and SHA-256.
        sha256 = None
        sha256_ok = None
    if verify_sha256:
        verified = bool(present and size_ok and sha256_ok)
    else:
        verified = bool(present)
    return {
        "path": str(path),
        "present": present,
        "size": size,
        "expected_size": MODEL_SIZE_BYTES,
        "size_ok": size_ok,
        "sha256": sha256,
        "expected_sha256": MODEL_SHA256,
        "sha256_ok": sha256_ok,
        "verified": verified,
        "verification": "existence-only (injected/test callable)" if not verify_sha256 else "size+sha256",
        "license": MODEL_LICENSE,
        "license_sha256": MODEL_LICENSE_SHA256,
        "source": f"{REPO_ID}/{MODEL_SUBDIR}/{MODEL_FILENAME}",
        "revision": MODEL_REVISION,
    }


def torch_runtime_status() -> dict:
    spec = importlib.util.find_spec("torch")
    installed = spec is not None
    version = None
    if installed:
        try:
            version = importlib.metadata.version("torch")
        except Exception:  # noqa: BLE001
            version = "unknown"
    return {"runtime": "torch", "installed": installed, "version": version, "device": "cpu"}


def resolve_captioner_dir(model_path: str | os.PathLike[str] | None = None):
    """Resolve the companion ``icon_caption`` dir for a detector model path.

    ``AIVELA_OMNIPARSER_V3_CAPTIONER_DIR`` (if set) wins; otherwise the folder
    is looked up next to the detector assets (sibling of ``icon_detect_v3`` or
    ``<model_dir>/icon_caption``), which resolves to the default cache path for
    the default model and keeps custom model installs self-contained.
    """
    from .florence_captioner import ENV_MODEL_DIR, default_model_dir

    env_dir = os.environ.get(ENV_MODEL_DIR, "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    resolved = resolve_model_path(model_path)
    parent = resolved.parent
    if parent.name == MODEL_SUBDIR:
        return parent.parent / "icon_caption"
    return parent / "icon_caption"


def captioner_status(
    model_dir: str | os.PathLike[str] | None = None,
    *,
    verify_sha256: bool = True,
    model_path: str | os.PathLike[str] | None = None,
) -> dict:
    """Honest MIT icon_caption captioner status (weights + runtime, no load)."""
    if model_dir is None and model_path is not None:
        model_dir = resolve_captioner_dir(model_path)
    return _florence_captioner_status(model_dir, verify_sha256=verify_sha256)


def _format_reason(status: dict) -> str | None:
    weights = status["weights"]
    runtime = status["runtime"]
    if not weights["present"]:
        return (
            f"weights not installed (expected {weights['path']}); "
            "icon-only/no-text custom-drawn controls are not supported yet"
        )
    if not weights["verified"]:
        if not weights["size_ok"]:
            return (
                f"weights at {weights['path']} failed verification: "
                f"size {weights['size']} != expected {weights['expected_size']}"
            )
        return (
            f"weights at {weights['path']} failed verification: "
            f"sha256 {weights['sha256']} != expected {weights['expected_sha256']}"
        )
    if not runtime["installed"]:
        return (
            f"weights verified at {weights['path']} but torch runtime is not installed "
            "in this Python environment"
        )
    return None


def detector_status(
    model_path: str | os.PathLike[str] | None = None,
    *,
    verify_sha256: bool = True,
) -> dict:
    """Honest status of the OmniParser v3 pipeline (no inference is run)."""
    resolved_model_path = resolve_model_path(model_path)
    weights = model_weights_status(resolved_model_path, verify_sha256=verify_sha256)
    runtime = torch_runtime_status()
    captioner = captioner_status(model_path=resolved_model_path, verify_sha256=verify_sha256)
    probe = {"weights": weights, "runtime": runtime}
    available = bool(weights["verified"] and runtime["installed"])
    reason = None if available else _format_reason(probe)
    return {
        "available": available,
        "name": "OmniParser icon_detect_v3 (MIT) + Florence-2 captioner",
        "reason": reason,
        "policy": POLICY,
        "license": MODEL_LICENSE,
        "mode": (
            "detector-only (no captioner; generic 'icon' labels)"
            if available and not captioner["available"]
            else ("full" if available else "unavailable")
        ),
        "weights": weights,
        "runtime": runtime,
        "captioner": captioner,
        "provenance": {
            "repo": REPO_ID,
            "folder": MODEL_SUBDIR,
            "revision": MODEL_REVISION,
            "model_urls": list(MODEL_URLS),
            "license_urls": list(LICENSE_URLS),
            "license_sha256": MODEL_LICENSE_SHA256,
            "detector_license": MODEL_LICENSE,
            "old_agpl_icon_detect_used": False,
            "captioner_license": "MIT",
        },
    }


# --------------------------------------------------------------------- decode

def _to_numpy(value: Any) -> Any:
    import numpy as np

    if hasattr(value, "detach"):
        value = value.detach().cpu().numpy()
    return np.asarray(value, dtype=np.float32)


def _sigmoid(x: Any) -> Any:
    import numpy as np

    clipped = np.clip(x, -60.0, 60.0)
    return 1.0 / (1.0 + np.exp(-clipped))


def nms_indices(boxes: Any, scores: Any, iou_threshold: float) -> Any:
    """Greedy non-maximum suppression on xyxy boxes already sorted by score."""
    import numpy as np

    boxes = np.asarray(boxes, dtype=np.float32)
    scores = np.asarray(scores, dtype=np.float32)
    if len(boxes) == 0:
        return np.empty((0,), dtype=np.int64)
    widths = np.clip(boxes[:, 2] - boxes[:, 0], 0.0, None)
    heights = np.clip(boxes[:, 3] - boxes[:, 1], 0.0, None)
    areas = widths * heights
    keep: list[int] = []
    remaining = np.arange(len(boxes), dtype=np.int64)
    threshold = float(iou_threshold)
    while remaining.size:
        i = int(remaining[0])
        keep.append(i)
        if remaining.size == 1:
            break
        rest = remaining[1:]
        xx0 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy0 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx1 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy1 = np.minimum(boxes[i, 3], boxes[rest, 3])
        inter = np.clip(xx1 - xx0, 0.0, None) * np.clip(yy1 - yy0, 0.0, None)
        union = areas[i] + areas[rest] - inter
        iou = np.where(union > 0.0, inter / np.maximum(union, 1e-9), 0.0)
        remaining = rest[iou <= threshold]
    return np.asarray(keep, dtype=np.int64)


def decode_raw_outputs(
    outputs: Sequence[Any],
    *,
    scale: float,
    width: int,
    height: int,
    conf_threshold: float = DEFAULT_CONF_THRESHOLD,
    iou_threshold: float = DEFAULT_IOU_THRESHOLD,
) -> list[tuple[tuple[float, float, float, float], float]]:
    """Decode icon_detect_v3 raw heads per the published model card.

    ``outputs`` is ``(cls_logits, box_ltrb)`` per stride in ``STRIDES`` order.
    Class logits need a sigmoid; the 4 box channels are left/top/right/bottom
    distances from each grid-cell centre, in grid units. Returns
    ``[((x0, y0, x1, y1), score), ...]`` in original-image local pixels,
    sorted by descending score after NMS.
    """
    import numpy as np

    if outputs is None or len(outputs) != 2 * len(STRIDES):
        raise ValueError(
            f"icon_detect_v3 expects {2 * len(STRIDES)} output tensors, got "
            f"{0 if outputs is None else len(outputs)}"
        )
    if not (scale > 0 and width > 0 and height > 0):
        raise ValueError("scale, width and height must be positive")
    boxes_all: list[Any] = []
    scores_all: list[Any] = []
    for index, stride in enumerate(STRIDES):
        cls = _to_numpy(outputs[2 * index])
        ltrb = _to_numpy(outputs[2 * index + 1])
        if cls.ndim != 4 or cls.shape[0] != 1 or cls.shape[1] != 1 or cls.shape[2] != cls.shape[3]:
            raise ValueError(f"unexpected class head shape for stride {stride}: {cls.shape}")
        grid = int(cls.shape[-1])
        if ltrb.shape != (1, 4, grid, grid):
            raise ValueError(
                f"unexpected box head shape for stride {stride}: {ltrb.shape}, expected (1, 4, {grid}, {grid})"
            )
        probs = _sigmoid(cls[0, 0])
        gy, gx = np.meshgrid(
            np.arange(grid, dtype=np.float32),
            np.arange(grid, dtype=np.float32),
            indexing="ij",
        )
        cx, cy = gx + 0.5, gy + 0.5
        left, top, right, bottom = ltrb[0]
        boxes = np.stack(
            [
                (cx - left) * stride,
                (cy - top) * stride,
                (cx + right) * stride,
                (cy + bottom) * stride,
            ],
            axis=-1,
        ).reshape(-1, 4)
        boxes_all.append(boxes)
        scores_all.append(probs.reshape(-1))
    boxes = np.concatenate(boxes_all, axis=0)
    scores = np.concatenate(scores_all, axis=0)
    mask = np.isfinite(scores) & (scores > float(conf_threshold))
    boxes = boxes[mask]
    scores = scores[mask]
    order = np.argsort(-scores, kind="stable")
    boxes = boxes[order]
    scores = scores[order]
    keep = nms_indices(boxes, scores, iou_threshold)
    boxes = boxes[keep]
    scores = scores[keep]
    if len(boxes):
        # Letterbox padding is top-left anchored, so mapping back is a single
        # division by the scale factor.
        boxes = boxes / float(scale)
        boxes[:, 0::2] = np.clip(boxes[:, 0::2], 0.0, float(width))
        boxes[:, 1::2] = np.clip(boxes[:, 1::2], 0.0, float(height))
    return [
        ((float(b[0]), float(b[1]), float(b[2]), float(b[3])), float(s))
        for b, s in zip(boxes, scores)
    ]


def letterbox_canvas(image: Any, imgsz: int = IMGSZ) -> tuple[Any, float, int, int]:
    """Return (uint8 RGB canvas, scale, original width, original height)."""
    import numpy as np
    from PIL import Image

    if imgsz <= 0:
        raise ValueError("imgsz must be positive")
    if hasattr(image, "convert"):
        rgb = image.convert("RGB")
    else:
        rgb = Image.fromarray(np.asarray(image)).convert("RGB")
    width, height = int(rgb.width), int(rgb.height)
    if width <= 0 or height <= 0:
        raise ValueError("image must be non-empty")
    scale = min(float(imgsz) / float(width), float(imgsz) / float(height))
    new_w = max(1, int(round(width * scale)))
    new_h = max(1, int(round(height * scale)))
    resized = rgb.resize((new_w, new_h), Image.BILINEAR)
    canvas = Image.new("RGB", (int(imgsz), int(imgsz)), PAD_COLOR)
    canvas.paste(resized, (0, 0))
    return np.asarray(canvas, dtype=np.uint8), scale, width, height


def _clean_caption(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return text[:80]


class OmniParserV3Detector:
    """MIT OmniParser icon_detect_v3 regions as ``VisualRegion`` candidates.

    ``available()`` is gated on a verified local weight file (size + SHA-256)
    and the TorchScript runtime. For unit tests only, an ``inference`` callable
    and/or ``verify_weights=False`` may be injected; that path never touches
    the network or real weights and is not acceptance evidence.
    """

    name = "omniparser-icon_detect_v3"

    def __init__(
        self,
        model_path: str | os.PathLike[str] | None = None,
        *,
        inference: Callable[[Any, int], Sequence[Any]] | None = None,
        verify_weights: bool = True,
        conf_threshold: float = DEFAULT_CONF_THRESHOLD,
        iou_threshold: float = DEFAULT_IOU_THRESHOLD,
        imgsz: int = IMGSZ,
        max_regions: int = 40,
        captioner: Callable[[Any], str] | None = None,
        captioner_dir: str | os.PathLike[str] | None = None,
        auto_captioner: bool = True,
    ):
        self.model_path = resolve_model_path(model_path)
        self._inference = inference
        self.verify_weights = bool(verify_weights)
        self.conf_threshold = float(conf_threshold)
        self.iou_threshold = float(iou_threshold)
        self.imgsz = max(32, int(imgsz))
        self.max_regions = max(1, int(max_regions))
        self.captioner = captioner
        self.captioner_dir = captioner_dir
        self.auto_captioner = bool(auto_captioner)
        self._auto_captioner: Florence2Captioner | None = None
        self._auto_captioner_checked = False
        self._model: Any = None
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- probes
    def _weights_status(self) -> dict:
        return model_weights_status(self.model_path, verify_sha256=self.verify_weights)

    def _runtime_status(self) -> dict:
        if self._inference is not None:
            return {"runtime": "injected", "installed": True, "version": None, "device": "cpu"}
        return torch_runtime_status()

    def available(self) -> bool:
        weights = self._weights_status()
        if not weights["verified"]:
            return False
        return bool(self._runtime_status()["installed"])

    def _unavailable_reason(self) -> str | None:
        return _format_reason({"weights": self._weights_status(), "runtime": self._runtime_status()})

    def describe(self) -> dict:
        weights = self._weights_status()
        runtime = self._runtime_status()
        available = bool(weights["verified"] and runtime["installed"])
        if self.captioner is None:
            captioner = captioner_status(
                self.captioner_dir,
                verify_sha256=self.verify_weights,
                model_path=self.model_path,
            )
            captioner["auto_integration"] = bool(
                self.auto_captioner and self.verify_weights and self._inference is None
            )
        elif callable(getattr(self.captioner, "describe", None)):
            captioner = self.captioner.describe()
        else:
            captioner = {
                "name": getattr(self.captioner, "name", getattr(self.captioner, "__name__", "custom-captioner")),
                "available": True,
                "license": None,
                "source": "caller-injected",
            }
        return {
            "name": self.name,
            "available": available,
            "reason": None if available else _format_reason({"weights": weights, "runtime": runtime}),
            "license": MODEL_LICENSE,
            "policy": POLICY,
            "imgsz": self.imgsz,
            "strides": list(STRIDES),
            "conf_threshold": self.conf_threshold,
            "iou_threshold": self.iou_threshold,
            "max_regions": self.max_regions,
            "inference": "injected" if self._inference is not None else "torchscript",
            "weights": weights,
            "runtime": runtime,
            "captioner": captioner,
        }

    # ------------------------------------------------------------- inference
    def _get_torch_model(self) -> Any:
        if self._model is None:
            with self._lock:
                if self._model is None:
                    import torch

                    self._model = torch.jit.load(str(self.model_path), map_location="cpu").eval()
        return self._model

    def _run_inference(self, canvas: Any) -> Sequence[Any]:
        if self._inference is not None:
            return self._inference(canvas, self.imgsz)
        import numpy as np
        import torch

        model = self._get_torch_model()
        array = np.array(canvas, dtype=np.uint8, copy=True, order="C")
        tensor = torch.from_numpy(array).permute(2, 0, 1).float()[None] / 255.0
        with torch.no_grad():
            return model(tensor)

    def _resolve_captioner(self) -> Callable[[Any], str] | None:
        if self.captioner is not None:
            return self.captioner
        # Auto-attach only on the real detector path (verified weights, real
        # TorchScript inference); injected/mocked test paths stay deterministic.
        if not (self.auto_captioner and self.verify_weights and self._inference is None):
            return None
        if not self._auto_captioner_checked:
            with self._lock:
                if not self._auto_captioner_checked:
                    candidate = Florence2Captioner(
                        model_dir=self.captioner_dir
                        if self.captioner_dir is not None
                        else resolve_captioner_dir(self.model_path)
                    )
                    self._auto_captioner = candidate if candidate.available() else None
                    self._auto_captioner_checked = True
        return self._auto_captioner

    def _caption(self, rgb: Any, xyxy: tuple[float, float, float, float]) -> tuple[str, bool]:
        captioner = self._resolve_captioner()
        if captioner is None:
            return "icon", False
        x0, y0, x1, y1 = xyxy
        crop = rgb.crop((
            max(0, int(round(x0))),
            max(0, int(round(y0))),
            max(1, int(round(x1))),
            max(1, int(round(y1))),
        ))
        try:
            raw = captioner(crop)
        except Exception:  # noqa: BLE001
            return "icon", False
        text = _clean_caption(raw)
        if not text:
            return "icon", False
        if text == MASK or is_sensitive_caption(text):
            return MASK, True
        return text, False

    # ---------------------------------------------------------------- detect
    def detect(
        self,
        image: Any,
        *,
        origin: tuple[int, int] = (0, 0),
        max_regions: int | None = None,
    ) -> list[Any]:
        from .detector import VisualRegion

        if not self.available():
            raise RuntimeError(f"OmniParser icon_detect_v3 is not available: {self._unavailable_reason()}")
        limit = self.max_regions if max_regions is None else max(1, int(max_regions))
        canvas, scale, width, height = letterbox_canvas(image, self.imgsz)
        outputs = self._run_inference(canvas)
        detections = decode_raw_outputs(
            outputs,
            scale=scale,
            width=width,
            height=height,
            conf_threshold=self.conf_threshold,
            iou_threshold=self.iou_threshold,
        )
        from PIL import Image

        rgb = image.convert("RGB") if hasattr(image, "convert") else Image.fromarray(image).convert("RGB")
        ox, oy = int(origin[0]), int(origin[1])
        regions: list[Any] = []
        for (x0, y0, x1, y1), score in detections:
            if len(regions) >= limit:
                break
            # Integer local bbox clamped to the source image.
            bx0 = max(0, min(width, int(round(x0))))
            by0 = max(0, min(height, int(round(y0))))
            bx1 = max(0, min(width, int(round(x1))))
            by1 = max(0, min(height, int(round(y1))))
            bw, bh = bx1 - bx0, by1 - by0
            if bw < 2 or bh < 2:
                continue
            label, sensitive = self._caption(rgb, (x0, y0, x1, y1))
            names = () if sensitive or label == "icon" else tuple(part for part in label.casefold().split(" ") if part)
            regions.append(
                VisualRegion(
                    region_id=f"icon_{len(regions) + 1}",
                    kind="icon",
                    label=MASK if sensitive else label,
                    bbox=(bx0 + ox, by0 + oy, bw, bh),
                    confidence=float(score),
                    source=self.name,
                    sensitive=bool(sensitive),
                    semantic_names=names,
                    coordinate_space="global_physical_px",
                )
            )
        return regions


__all__ = [
    "CAPTIONER_NAME",
    "CAPTIONER_SHA256",
    "CAPTIONER_SIZE_BYTES",
    "DEFAULT_CONF_THRESHOLD",
    "DEFAULT_IOU_THRESHOLD",
    "ENV_MODEL_DIR",
    "ENV_MODEL_PATH",
    "IMGSZ",
    "MODEL_FILENAME",
    "MODEL_LICENSE",
    "MODEL_LICENSE_SHA256",
    "MODEL_REVISION",
    "MODEL_SHA256",
    "MODEL_SIZE_BYTES",
    "MODEL_URLS",
    "POLICY",
    "OmniParserV3Detector",
    "captioner_status",
    "decode_raw_outputs",
    "default_model_path",
    "detector_status",
    "letterbox_canvas",
    "model_weights_status",
    "nms_indices",
    "resolve_captioner_dir",
    "resolve_model_path",
    "torch_runtime_status",
]
