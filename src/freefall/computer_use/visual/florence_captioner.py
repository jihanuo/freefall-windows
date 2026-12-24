"""Optional MIT ``icon_caption`` (Florence-2 base) icon captioner.

Provenance (verified 2026-12-24 against the Microsoft ModelScope mirror API,
the repo model card and the per-folder LICENSE files):

* ``microsoft/OmniParser-v2.0`` folder ``icon_caption``:
  - ``LICENSE`` (1140 bytes, MIT, sha256
    ``d9a1b1e30d633d5732ea18e3cba9538d293ebc53e1a9e4e96ab739e0c5c4f1cb``).
  - ``model.safetensors`` (1083916964 bytes, sha256
    ``01b934b0fe2d07b181e2d07752f16ae27c9d0ea88ddffe13a9a003aa9680f233``).
  - ``config.json`` (5748 bytes) + ``generation_config.json`` (292 bytes),
    pinned by sha256 below.
* The model card license table marks ``icon_caption`` **MIT** (and pairs it
  with MIT ``icon_detect_v3``); the old AGPL ``icon_detect`` is never used.
* ``icon_caption`` ships weights/config only. Tokenizer, image processor and
  the Florence-2 remote code come from ``microsoft/Florence-2-base-ft``
  (MIT per its model card and ``LICENSE``, revision
  ``f6c1a25888ffc1d945ee8a1a77ac833c7303d46e``); the Python source headers in
  that repo carry an Apache-2.0 notice, also permissive.

Everything is loaded from local files only (``local_files_only=True`` with
the config ``auto_map`` resolved to the pinned local modules); no network or
cloud upload happens at runtime. Torch is imported lazily on the first
caption so importing this module (and ``icon_detector``) stays light in
environments without torch/transformers. The model runs on CPU in float32.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable

from .ocr import MASK, SENSITIVE_TEXT_RE

REPO_ID = "microsoft/OmniParser-v2.0"
MODEL_SUBDIR = "icon_caption"
MODEL_FILENAME = "model.safetensors"
CAPTIONER_NAME = "icon_caption (Florence-2 base, MIT)"
MODEL_LICENSE = "MIT"

# microsoft/OmniParser-v2.0/icon_caption (ModelScope files API, 2026-12-24)
MODEL_LICENSE_SHA256 = "d9a1b1e30d633d5732ea18e3cba9538d293ebc53e1a9e4e96ab739e0c5c4f1cb"
MODEL_LICENSE_SIZE_BYTES = 1140
MODEL_SHA256 = "01b934b0fe2d07b181e2d07752f16ae27c9d0ea88ddffe13a9a003aa9680f233"
MODEL_SIZE_BYTES = 1083916964
MODEL_REVISION = "9c0eed6503ac1a9d63c34d20db287eab1bcaf411"
REPO_COMMIT = "0a399aea63dca4d5b4223c5b4b2973e3d8ecaba4"
CONFIG_FILENAME = "config.json"
CONFIG_SHA256 = "1c3c63bb16910b8fa7f3b74fb7ae4c8ffefbe7b008847e2e0b21be6aa807593b"
CONFIG_SIZE_BYTES = 5748
GENERATION_CONFIG_FILENAME = "generation_config.json"
GENERATION_CONFIG_SHA256 = "a2ef03e814a7ecbf6fcfe7479afd3e7385c6800202fcede1dc1bc01849375464"
GENERATION_CONFIG_SIZE_BYTES = 292

# Tokenizer / processor / modeling code from Florence-2-base-ft (MIT).
SUPPORT_REPO_ID = "microsoft/Florence-2-base-ft"
SUPPORT_REVISION = "f6c1a25888ffc1d945ee8a1a77ac833c7303d46e"
SUPPORT_FILES = {
    "florence2_base_ft_LICENSE": {
        "size": 1141,
        "sha256": "c2cfccb812fe482101a8f04597dfc5a9991a6b2748266c47ac91b6a5aae15383",
        "source": f"{SUPPORT_REPO_ID}/LICENSE",
        "license": True,
    },
    "configuration_florence2.py": {
        "size": 15125,
        "sha256": "653bafddc9651eaff1583a16db4a2bb27d33ec7d541dfab7201aaa4ecaa1cfbf",
        "source": f"{SUPPORT_REPO_ID}/configuration_florence2.py",
    },
    "modeling_florence2.py": {
        "size": 127415,
        "sha256": "5bb7aa72c6ba62e96e1bbae6bc1aaf7b4e8e28cdfc62e670de3d5b67eeab1fdf",
        "source": f"{SUPPORT_REPO_ID}/modeling_florence2.py",
    },
    "processing_florence2.py": {
        "size": 46372,
        "sha256": "4bd7158536cbf1c7891fc8efd94437d79fd09f07f539c7398fab8a885d7d8bca",
        "source": f"{SUPPORT_REPO_ID}/processing_florence2.py",
    },
    "preprocessor_config.json": {
        "size": 806,
        "sha256": "2f5921bbc53c7cc04251e1027b45b1cec726276be6db23d1bb40641bfbe2cf29",
        "source": f"{SUPPORT_REPO_ID}/preprocessor_config.json",
    },
    "tokenizer.json": {
        "size": 1355863,
        "sha256": "847bbeab6174d66a88898f729d52fa8d355fafe1bea101cf960dd404581df70e",
        "source": f"{SUPPORT_REPO_ID}/tokenizer.json",
    },
    "tokenizer_config.json": {
        "size": 34,
        "sha256": "79ffcf43af8ebda99d165f61d243180da2e2639952e41e71e11611c18770489c",
        "source": f"{SUPPORT_REPO_ID}/tokenizer_config.json",
    },
    "vocab.json": {
        "size": 1099884,
        "sha256": "394fdc63c71aabe0a9b97117f5d62fb5fcc4d59b2b3ea929a3929e6a53217b3c",
        "source": f"{SUPPORT_REPO_ID}/vocab.json",
    },
}

_MODELSCOPE_BASE = "https://www.modelscope.cn/api/v1/models/microsoft/OmniParser-v2.0/repo"
HF_BASE = "https://huggingface.co/microsoft/OmniParser-v2.0/resolve/main"
HF_MIRROR_BASE = "https://hf-mirror.com/microsoft/OmniParser-v2.0/resolve/main"
SUPPORT_HF_BASE = f"https://huggingface.co/{SUPPORT_REPO_ID}/resolve/main"
SUPPORT_MIRROR_BASE = f"https://hf-mirror.com/{SUPPORT_REPO_ID}/resolve/main"

MODEL_URLS = (
    f"{_MODELSCOPE_BASE}?Revision=master&FilePath=icon_caption/model.safetensors",
    f"{HF_MIRROR_BASE}/icon_caption/model.safetensors",
    f"{HF_BASE}/icon_caption/model.safetensors",
)
LICENSE_URLS = (
    f"{_MODELSCOPE_BASE}?Revision=master&FilePath=icon_caption%2FLICENSE",
    f"{HF_MIRROR_BASE}/icon_caption/LICENSE",
    f"{HF_BASE}/icon_caption/LICENSE",
)
MODELSCOPE_FILES_API = f"{_MODELSCOPE_BASE}/files?Revision=master&Root=icon_caption"
SUPPORT_URLS = {
    name: (f"{SUPPORT_MIRROR_BASE}/{name}", f"{SUPPORT_HF_BASE}/{name}")
    for name in SUPPORT_FILES
}

ENV_MODEL_DIR = "AIVELA_OMNIPARSER_V3_CAPTIONER_DIR"

PROMPT = "<CAPTION>"
CROP_SIZE = 64
MAX_NEW_TOKENS = 20
MAX_CAPTION_CHARS = 80
DEVICE = "cpu"
REQUIRED_RUNTIME = ("torch", "transformers", "tokenizers", "timm", "einops", "safetensors")
POLICY = (
    "only MIT icon_caption weights with pinned hashes; Florence-2 code MIT/Apache-2.0; "
    "local CPU only, no cloud upload; old AGPL icon_detect never used"
)

_PROMPT_ECHO = "what does the image describe?"
_ANGLE_TAG_RE = re.compile(r"<[^<>\n]{1,40}>")
_EXTRA_SENSITIVE = (
    r"payment|credit\s*card|card\s*number|billing|bank\s*account|wallet|pin\s*code|"
    r"verification(?:\s*code)?|captcha|"
    r"支付|付款|银行|信用卡|银行卡"
)
CAPTION_SENSITIVE_RE = re.compile(f"(?:{SENSITIVE_TEXT_RE.pattern})|(?:{_EXTRA_SENSITIVE})", re.IGNORECASE)

_HASH_CACHE: dict[tuple[str, int, int], str] = {}
_HASH_LOCK = threading.Lock()


def default_model_dir() -> Path:
    return Path.home() / ".cache" / "aivela" / "omniparser" / MODEL_SUBDIR


def resolve_model_dir(model_dir: str | os.PathLike[str] | None = None) -> Path:
    if model_dir is not None and str(model_dir).strip():
        return Path(model_dir).expanduser()
    env_dir = os.environ.get(ENV_MODEL_DIR, "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return default_model_dir()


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


def is_sensitive_caption(text: Any) -> bool:
    """Same boundary as OCR masking, plus common payment/card phrases."""
    return bool(CAPTION_SENSITIVE_RE.search(str(text or "")))


def sanitize_caption(value: Any, *, max_chars: int = MAX_CAPTION_CHARS) -> str:
    """Short, single-line caption with task tags stripped and secrets masked."""
    limit = max(1, int(max_chars))
    text = str(value or "")
    text = _ANGLE_TAG_RE.sub(" ", text)
    text = " ".join(text.split()).strip()
    lowered = text.casefold()
    if lowered.startswith(_PROMPT_ECHO):
        text = text[len(_PROMPT_ECHO):].lstrip(" :.-")
    text = text.strip(" \"'")
    if not text:
        return ""
    if is_sensitive_caption(text):
        return MASK
    if len(text) > limit:
        cut = text[:limit]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        text = cut.rstrip(" ,;:.-")
        if not text:
            text = cut[:limit]
    if is_sensitive_caption(text):
        return MASK
    return text[:limit]


def _looks_like_mit_license(text: str) -> bool:
    return (
        "MIT License" in text
        and "Copyright (c) Microsoft Corporation." in text
        and "Permission is hereby granted, free of charge" in text
        and "THE SOFTWARE IS PROVIDED" in text
    )


def _check_file(path: Path, size: int, sha256: str, source: str, *, verify_sha256: bool) -> dict:
    present = path.is_file()
    actual_size = path.stat().st_size if present else None
    size_ok = bool(present and actual_size == int(size))
    actual_sha = None
    sha_ok: bool | None = False
    if not present or not verify_sha256:
        sha_ok = None if not present else sha_ok
    if present and verify_sha256:
        actual_sha = _sha256_cached(path)
        sha_ok = bool(actual_sha == sha256)
    verified = bool(present and ((size_ok and sha_ok) if verify_sha256 else True))
    return {
        "path": str(path),
        "present": present,
        "size": actual_size,
        "expected_size": int(size),
        "size_ok": size_ok,
        "sha256": actual_sha,
        "expected_sha256": sha256,
        "sha256_ok": sha_ok,
        "verified": verified,
        "source": source,
    }


def _spec_table() -> dict[str, dict]:
    specs = {
        MODEL_FILENAME: {
            "label": "weights",
            "size": MODEL_SIZE_BYTES,
            "sha256": MODEL_SHA256,
            "source": f"{REPO_ID}/{MODEL_SUBDIR}/{MODEL_FILENAME}",
            "license": False,
        },
        CONFIG_FILENAME: {
            "label": "config",
            "size": CONFIG_SIZE_BYTES,
            "sha256": CONFIG_SHA256,
            "source": f"{REPO_ID}/{MODEL_SUBDIR}/{CONFIG_FILENAME}",
            "license": False,
        },
        GENERATION_CONFIG_FILENAME: {
            "label": "generation_config",
            "size": GENERATION_CONFIG_SIZE_BYTES,
            "sha256": GENERATION_CONFIG_SHA256,
            "source": f"{REPO_ID}/{MODEL_SUBDIR}/{GENERATION_CONFIG_FILENAME}",
            "license": False,
        },
        "LICENSE": {
            "label": "license",
            "size": MODEL_LICENSE_SIZE_BYTES,
            "sha256": MODEL_LICENSE_SHA256,
            "source": f"{REPO_ID}/{MODEL_SUBDIR}/LICENSE",
            "license": True,
        },
    }
    for name, info in SUPPORT_FILES.items():
        specs[name] = {
            "label": "support",
            "size": info["size"],
            "sha256": info["sha256"],
            "source": info["source"],
            "license": bool(info.get("license", False)),
        }
    return specs


def files_status(model_dir: str | os.PathLike[str] | None = None, *, verify_sha256: bool = True) -> dict:
    """Verify the pinned local asset set (size + SHA-256) without loading torch."""
    root = resolve_model_dir(model_dir)
    entries: dict[str, dict] = {}
    for name, spec in _spec_table().items():
        entry = _check_file(root / name, spec["size"], spec["sha256"], spec["source"], verify_sha256=verify_sha256)
        entry["role"] = spec["label"]
        if spec["license"] and entry["present"] and verify_sha256:
            try:
                text = (root / name).read_text(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                text = ""
            entry["is_mit_license"] = _looks_like_mit_license(text)
            entry["verified"] = bool(entry["verified"] and entry["is_mit_license"])
        entries[name] = entry
    required = list(entries)
    missing = [name for name in required if not entries[name]["present"]]
    failed = [name for name in required if entries[name]["present"] and not entries[name]["verified"]]
    return {
        "model_dir": str(root),
        "files": entries,
        "weights": entries[MODEL_FILENAME],
        "license": entries["LICENSE"],
        "support": {name: entries[name] for name in SUPPORT_FILES},
        "missing": missing,
        "failed": failed,
        "verified": not missing and not failed,
        "verification": "size+sha256" if verify_sha256 else "existence-only (injected/test callable)",
        "total_expected_bytes": sum(entries[name]["expected_size"] for name in required),
    }


def runtime_status() -> dict:
    """Check torch/transformers/tokenizer deps without importing torch."""
    packages: dict[str, dict] = {}
    missing: list[str] = []
    for name in REQUIRED_RUNTIME:
        installed = importlib.util.find_spec(name) is not None
        version = None
        if installed:
            try:
                version = importlib.metadata.version(name)
            except Exception:  # noqa: BLE001
                version = "unknown"
        packages[name] = {"installed": installed, "version": version}
        if not installed:
            missing.append(name)
    return {
        "runtime": "torch-cpu",
        "installed": not missing,
        "missing": missing,
        "packages": packages,
        "device": DEVICE,
    }


def _format_reason(status: dict) -> str | None:
    files = status["files"]
    runtime = status["runtime"]
    root = files["model_dir"]
    missing = list(files.get("missing") or [])
    failed = list(files.get("failed") or [])
    if MODEL_FILENAME in missing:
        return (
            f"weights not installed (expected {files['weights']['path']}); "
            "regions fall back to the generic 'icon' label"
        )
    if missing:
        return f"captioner model files missing in {root}: {', '.join(missing[:6])}"
    if failed:
        first = failed[0]
        entry = files["files"][first]
        if entry.get("is_mit_license") is False:
            return f"license file {entry['path']} is not the expected MIT text"
        if not entry.get("size_ok"):
            return (
                f"file {entry['path']} failed verification: "
                f"size {entry['size']} != expected {entry['expected_size']}"
            )
        return (
            f"file {entry['path']} failed verification: "
            f"sha256 {entry['sha256']} != expected {entry['expected_sha256']}"
        )
    if not runtime["installed"]:
        missing_deps = ", ".join(runtime.get("missing") or []) or "torch/transformers"
        return (
            f"model files verified at {root} but captioner runtime deps are not installed "
            f"(missing: {missing_deps})"
        )
    return None


def captioner_status(
    model_dir: str | os.PathLike[str] | None = None,
    *,
    verify_sha256: bool = True,
    runtime: dict | None = None,
) -> dict:
    """Honest captioner status (files + runtime); never downloads or loads weights."""
    root = resolve_model_dir(model_dir)
    rt = runtime if runtime is not None else runtime_status()
    files = files_status(root, verify_sha256=verify_sha256)
    available = bool(files["verified"] and rt.get("installed"))
    reason = None if available else _format_reason({"files": files, "runtime": rt})
    return {
        "name": CAPTIONER_NAME,
        "available": available,
        "reason": reason,
        "license": MODEL_LICENSE,
        "weights_bytes": MODEL_SIZE_BYTES,
        "weights_sha256": MODEL_SHA256,
        "source": f"{REPO_ID}/{MODEL_SUBDIR}/{MODEL_FILENAME}",
        "model_dir": str(root),
        "weights": files["weights"],
        "files": files,
        "runtime": rt,
        "provenance": {
            "repo": REPO_ID,
            "folder": MODEL_SUBDIR,
            "revision": REPO_COMMIT,
            "model_file_revision": MODEL_REVISION,
            "license_sha256": MODEL_LICENSE_SHA256,
            "license": MODEL_LICENSE,
            "support_repo": SUPPORT_REPO_ID,
            "support_revision": SUPPORT_REVISION,
            "support_license_sha256": SUPPORT_FILES["florence2_base_ft_LICENSE"]["sha256"],
            "support_license_note": "Florence-2-base-ft repo LICENSE is MIT; its Python source headers carry Apache-2.0",
            "model_urls": list(MODEL_URLS),
            "license_urls": list(LICENSE_URLS),
            "support_urls": {name: list(urls) for name, urls in SUPPORT_URLS.items()},
            "files_api": MODELSCOPE_FILES_API,
            "old_agpl_icon_detect_used": False,
        },
        "device": DEVICE,
        "prompt": PROMPT,
        "max_caption_chars": MAX_CAPTION_CHARS,
        "sensitive_redaction": True,
        "cloud_upload": False,
        "network_required_at_runtime": False,
        "policy": POLICY,
    }


def _load_local_components(model_dir: Path) -> tuple[Any, Any]:
    """Load Florence-2 model + processor from the pinned local folder only."""
    import torch
    from transformers import AutoImageProcessor, BartTokenizerFast
    from transformers.dynamic_module_utils import get_class_from_dynamic_module

    root = str(model_dir)
    local_only = {"local_files_only": True}
    config_cls = get_class_from_dynamic_module("configuration_florence2.Florence2Config", root)
    cfg = config_cls.from_pretrained(root)
    # Resolve the config auto_map to the pinned local modules (no HF hub lookup).
    cfg.auto_map = {
        "AutoConfig": "configuration_florence2.Florence2Config",
        "AutoModelForCausalLM": "modeling_florence2.Florence2ForConditionalGeneration",
    }
    tokenizer = BartTokenizerFast.from_pretrained(root, **local_only)
    image_processor = AutoImageProcessor.from_pretrained(root, **local_only)
    processor_cls = get_class_from_dynamic_module("processing_florence2.Florence2Processor", root)
    processor = processor_cls(image_processor=image_processor, tokenizer=tokenizer)
    model_cls = get_class_from_dynamic_module("modeling_florence2.Florence2ForConditionalGeneration", root)
    model = model_cls.from_pretrained(root, config=cfg, torch_dtype=torch.float32, **local_only)
    model.eval()
    model.to(DEVICE)
    return model, processor


class Florence2Captioner:
    """Lazy, local, CPU-only Florence-2 captioner for icon crops.

    ``caption(image)`` returns a short sanitized caption (sensitive phrases are
    replaced with ``[redacted]``). ``inference`` + ``verify_sha256=False`` are
    for offline unit tests only and are never acceptance evidence.
    """

    name = "florence2-icon-caption"

    def __init__(
        self,
        model_dir: str | os.PathLike[str] | None = None,
        *,
        verify_sha256: bool = True,
        inference: Callable[[Any], str] | None = None,
        max_new_tokens: int = MAX_NEW_TOKENS,
        max_caption_chars: int = MAX_CAPTION_CHARS,
    ):
        self.model_dir = resolve_model_dir(model_dir)
        self.verify_sha256 = bool(verify_sha256)
        self._inference = inference
        self.max_new_tokens = max(1, int(max_new_tokens))
        self.max_caption_chars = max(1, int(max_caption_chars))
        self._model: Any = None
        self._processor: Any = None
        self._lock = threading.Lock()

    def _runtime_status(self) -> dict:
        if self._inference is not None:
            return {
                "runtime": "injected",
                "installed": True,
                "missing": [],
                "packages": {},
                "device": DEVICE,
            }
        return runtime_status()

    def status(self) -> dict:
        return captioner_status(
            self.model_dir,
            verify_sha256=self.verify_sha256,
            runtime=self._runtime_status(),
        )

    def describe(self) -> dict:
        info = self.status()
        info.update(
            {
                "component": self.name,
                "loaded": self._model is not None,
                "lazy_load": True,
                "inference": "injected" if self._inference is not None else "transformers-local",
                "device": DEVICE,
            }
        )
        return info

    def available(self) -> bool:
        return bool(self.status()["available"])

    def _unavailable_reason(self) -> str | None:
        return self.status()["reason"]

    def _ensure_loaded(self) -> tuple[Any, Any]:
        if self._model is not None and self._processor is not None:
            return self._model, self._processor
        with self._lock:
            if self._model is None or self._processor is None:
                info = self.status()
                if not info["available"]:
                    raise RuntimeError(f"Florence2 captioner is not available: {info['reason']}")
                model, processor = _load_local_components(self.model_dir)
                self._model = model
                self._processor = processor
        return self._model, self._processor

    def caption(self, image: Any) -> str:
        if self._inference is not None:
            return sanitize_caption(self._inference(image), max_chars=self.max_caption_chars)
        model, processor = self._ensure_loaded()
        import torch
        from PIL import Image
        import numpy as np

        if hasattr(image, "convert"):
            rgb = image.convert("RGB")
        else:
            rgb = Image.fromarray(np.asarray(image)).convert("RGB")
        crop = rgb.resize((CROP_SIZE, CROP_SIZE), Image.BILINEAR)
        inputs = processor(images=[crop], text=[PROMPT], return_tensors="pt")
        input_ids = inputs["input_ids"].to(DEVICE)
        pixel_values = inputs["pixel_values"].to(DEVICE)
        with torch.inference_mode():
            generated = model.generate(
                input_ids=input_ids,
                pixel_values=pixel_values,
                max_new_tokens=self.max_new_tokens,
                num_beams=1,
                do_sample=False,
                early_stopping=False,
            )
        text = processor.batch_decode(generated, skip_special_tokens=True)[0]
        return sanitize_caption(text, max_chars=self.max_caption_chars)

    def __call__(self, image: Any) -> str:
        return self.caption(image)


__all__ = [
    "CAPTIONER_NAME",
    "CAPTION_SENSITIVE_RE",
    "CONFIG_FILENAME",
    "CONFIG_SHA256",
    "CONFIG_SIZE_BYTES",
    "CROP_SIZE",
    "DEVICE",
    "ENV_MODEL_DIR",
    "Florence2Captioner",
    "GENERATION_CONFIG_FILENAME",
    "GENERATION_CONFIG_SHA256",
    "GENERATION_CONFIG_SIZE_BYTES",
    "LICENSE_URLS",
    "MAX_CAPTION_CHARS",
    "MAX_NEW_TOKENS",
    "MODELSCOPE_FILES_API",
    "MODEL_FILENAME",
    "MODEL_LICENSE",
    "MODEL_LICENSE_SHA256",
    "MODEL_LICENSE_SIZE_BYTES",
    "MODEL_REVISION",
    "MODEL_SHA256",
    "MODEL_SIZE_BYTES",
    "MODEL_SUBDIR",
    "MODEL_URLS",
    "POLICY",
    "PROMPT",
    "REPO_COMMIT",
    "REPO_ID",
    "REQUIRED_RUNTIME",
    "SUPPORT_FILES",
    "SUPPORT_REPO_ID",
    "SUPPORT_REVISION",
    "SUPPORT_URLS",
    "captioner_status",
    "default_model_dir",
    "files_status",
    "is_sensitive_caption",
    "resolve_model_dir",
    "runtime_status",
    "sanitize_caption",
]
