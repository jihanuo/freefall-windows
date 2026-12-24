#!/usr/bin/env python3
"""V3 probe: MIT ``icon_caption`` Florence-2 captioner license + real captions.

Checks (never fabricates):

1. Upstream license/provenance over the Microsoft ModelScope mirror API and
   hf-mirror: confirms ``icon_caption`` files/hashes, MIT LICENSE text and the
   MIT ``Florence-2-base-ft`` tokenizer/code license. The AGPL ``icon_detect``
   folder is never touched.
2. Local pinned asset verification (weights + config + tokenizer/remote code
   size + SHA-256) and runtime package versions.
3. If verified files + deps are present, runs real CPU captions on in-memory
   synthetic icon crops (and the OmniParser v3 detector with the auto-attached
   captioner when icon_detect_v3 is available), recording actual captions and
   timings. No image leaves the machine and no cloud API is called.

Run in the torch/transformers environment:

  PYTHONPATH=D:/aivela/src D:/aivela/.venv/Scripts/python.exe \
      scripts/acceptance/v3_florence_captioner_probe.py
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import pathlib
import platform
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use.visual import florence_captioner as fc  # noqa: E402
from freefall.computer_use.visual.florence_captioner import (  # noqa: E402
    Florence2Captioner,
    captioner_status,
    default_model_dir,
    sanitize_caption,
)
from freefall.computer_use.visual.icon_detector import OmniParserV3Detector  # noqa: E402
from freefall.computer_use.visual.ocr import MASK  # noqa: E402

DEFAULT_OUT = ROOT / "docs" / "v3" / "runs" / "v3-florence-captioner-2026-12-24.json"
MODEL_CARD_URL = f"{fc._MODELSCOPE_BASE}?Revision=master&FilePath=README.md"
BASE_FT_API_URL = f"https://hf-mirror.com/api/models/{fc.SUPPORT_REPO_ID}"
BASE_FT_LICENSE_URL = f"https://hf-mirror.com/{fc.SUPPORT_REPO_ID}/resolve/main/LICENSE"
BASE_FT_LICENSE_SHA256 = fc.SUPPORT_FILES["florence2_base_ft_LICENSE"]["sha256"]
UA = {"User-Agent": "aivela-v3-florence-captioner-probe/1.0", "Connection": "close"}


def _fetch(url: str, timeout_s: float = 20.0, max_bytes: int = 2_000_000, retries: int = 3) -> tuple[int, bytes]:
    last: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return int(resp.status), resp.read(max_bytes)
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt + 1 < retries:
                time.sleep(1.0 + attempt)
    raise last if last is not None else RuntimeError("fetch failed")


def verify_license() -> dict:
    result: dict = {
        "expected_license": "MIT",
        "icon_caption_license_url": fc.LICENSE_URLS[0],
        "support_repo": fc.SUPPORT_REPO_ID,
        "support_license_url": BASE_FT_LICENSE_URL,
        "agpl_icon_detect_downloaded_or_used": False,
    }
    # 1) ModelScope files API metadata for the icon_caption folder.
    try:
        status, raw = _fetch(fc.MODELSCOPE_FILES_API, 20)
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        files = {
            item["Path"]: {
                "sha256": item.get("Sha256"),
                "size": item.get("Size"),
                "revision": item.get("Revision"),
                "is_lfs": item.get("IsLFS"),
            }
            for item in (payload.get("Data") or {}).get("Files", [])
        }
        checks = {
            "icon_caption/LICENSE": (fc.MODEL_LICENSE_SIZE_BYTES, fc.MODEL_LICENSE_SHA256),
            "icon_caption/config.json": (fc.CONFIG_SIZE_BYTES, fc.CONFIG_SHA256),
            "icon_caption/generation_config.json": (
                fc.GENERATION_CONFIG_SIZE_BYTES,
                fc.GENERATION_CONFIG_SHA256,
            ),
            "icon_caption/model.safetensors": (fc.MODEL_SIZE_BYTES, fc.MODEL_SHA256),
        }
        matches = {
            path: bool(
                files.get(path, {}).get("size") == size
                and files.get(path, {}).get("sha256") == sha
            )
            for path, (size, sha) in checks.items()
        }
        result["files_api"] = {
            "url": fc.MODELSCOPE_FILES_API,
            "http_status": status,
            "files": files,
            "pinned_matches": matches,
            "all_pinned_match": all(matches.values()),
        }
    except Exception as exc:  # noqa: BLE001
        result["files_api"] = {"url": fc.MODELSCOPE_FILES_API, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    # 2) Download and hash the icon_caption LICENSE text.
    try:
        status, raw = _fetch(fc.LICENSE_URLS[0], 20, 16384)
        text = raw.decode("utf-8", errors="replace")
        digest = hashlib.sha256(raw).hexdigest()
        result["icon_caption_license"] = {
            "url": fc.LICENSE_URLS[0],
            "http_status": status,
            "bytes": len(raw),
            "sha256": digest,
            "sha256_matches_pinned": digest == fc.MODEL_LICENSE_SHA256,
            "contains_mit_license_text": "MIT License" in text,
            "contains_microsoft_copyright": "Copyright (c) Microsoft Corporation." in text,
            "text": text,
        }
    except Exception as exc:  # noqa: BLE001
        result["icon_caption_license"] = {"url": fc.LICENSE_URLS[0], "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    # 3) Model card license table (icon_caption MIT; old icon_detect AGPL-3.0).
    try:
        status, raw = _fetch(MODEL_CARD_URL, 20, 32768)
        text = raw.decode("utf-8", errors="replace")
        rows = [line.strip() for line in text.splitlines() if line.strip().startswith("| `icon_")]
        result["model_card"] = {
            "url": MODEL_CARD_URL,
            "http_status": status,
            "license_table_rows": rows,
            "icon_caption_row_is_mit": any("`icon_caption`" in r and "| MIT |" in r for r in rows),
            "icon_detect_v3_row_is_mit": any("`icon_detect_v3`" in r and "| MIT |" in r for r in rows),
            "old_icon_detect_row_is_agpl": any("`icon_detect`" in r and "AGPL-3.0" in r and "icon_detect_" not in r for r in rows),
        }
    except Exception as exc:  # noqa: BLE001
        result["model_card"] = {"url": MODEL_CARD_URL, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    # 4) Florence-2-base-ft tokenizer/code license (MIT per model card + LICENSE).
    try:
        status, raw = _fetch(BASE_FT_API_URL, 20)
        meta = json.loads(raw.decode("utf-8", errors="replace"))
        result["support_model_api"] = {
            "url": BASE_FT_API_URL,
            "http_status": status,
            "model_id": meta.get("id"),
            "license_tag": [t for t in (meta.get("tags") or []) if str(t).startswith("license:")],
            "sha": meta.get("sha"),
        }
    except Exception as exc:  # noqa: BLE001
        result["support_model_api"] = {"url": BASE_FT_API_URL, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    try:
        status, raw = _fetch(BASE_FT_LICENSE_URL, 20, 16384)
        text = raw.decode("utf-8", errors="replace")
        digest = hashlib.sha256(raw).hexdigest()
        result["support_license"] = {
            "url": BASE_FT_LICENSE_URL,
            "http_status": status,
            "bytes": len(raw),
            "sha256": digest,
            "sha256_matches_pinned": digest == BASE_FT_LICENSE_SHA256,
            "is_mit_text": "MIT License" in text and "Permission is hereby granted" in text,
        }
    except Exception as exc:  # noqa: BLE001
        result["support_license"] = {"url": BASE_FT_LICENSE_URL, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    fa = result.get("files_api") or {}
    lic = result.get("icon_caption_license") or {}
    mc = result.get("model_card") or {}
    sup = result.get("support_license") or {}
    sup_api = result.get("support_model_api") or {}
    support_mit = bool(
        (sup.get("sha256_matches_pinned") and sup.get("is_mit_text"))
        or ("license:mit" in (sup_api.get("license_tag") or []))
    )
    result["verified"] = bool(
        fa.get("all_pinned_match")
        and lic.get("sha256_matches_pinned")
        and lic.get("contains_mit_license_text")
        and lic.get("contains_microsoft_copyright")
        and mc.get("icon_caption_row_is_mit")
        and support_mit
    )
    return result


def _package_versions() -> dict:
    names = ("torch", "torchvision", "transformers", "tokenizers", "timm", "einops", "safetensors", "huggingface-hub", "pillow", "numpy")
    out = {}
    for name in names:
        try:
            out[name] = importlib.metadata.version(name)
        except Exception:  # noqa: BLE001
            out[name] = None
    return out


def _file_sizes(root: pathlib.Path) -> list[dict]:
    rows = []
    for path in sorted(root.iterdir()):
        if path.is_file():
            rows.append({"name": path.name, "bytes": path.stat().st_size})
    return rows


def build_synthetic_image():
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (640, 360), (245, 245, 245))
    draw = ImageDraw.Draw(image)
    # Play button: blue circle + white triangle.
    draw.ellipse([40, 40, 120, 120], fill=(20, 120, 200))
    draw.polygon([(68, 58), (68, 102), (104, 80)], fill=(255, 255, 255))
    # Gear-like cog: grey ring with teeth.
    draw.ellipse([170, 40, 250, 120], fill=(80, 80, 80))
    for angle in range(0, 360, 45):
        import math

        x = 210 + int(48 * math.cos(math.radians(angle)))
        y = 80 + int(48 * math.sin(math.radians(angle)))
        draw.rectangle([x - 8, y - 8, x + 8, y + 8], fill=(80, 80, 80))
    draw.ellipse([195, 65, 225, 95], fill=(245, 245, 245))
    # Red heart-ish icon (two circles + triangle).
    draw.ellipse([290, 45, 330, 85], fill=(200, 50, 50))
    draw.ellipse([320, 45, 360, 85], fill=(200, 50, 50))
    draw.polygon([(292, 72), (358, 72), (325, 112)], fill=(200, 50, 50))
    # Save button.
    draw.rectangle([400, 60, 520, 100], outline=(0, 0, 0), width=2)
    draw.text((420, 70), "Save", fill=(0, 0, 0))
    # Password field (used only to exercise redaction if the model mentions it).
    draw.rectangle([400, 140, 560, 180], outline=(0, 0, 0), width=2)
    draw.text((412, 152), "Password", fill=(0, 0, 0))
    return image


CROPS = (
    ("play_button", (40, 40, 120, 120)),
    ("gear_cog", (170, 40, 250, 120)),
    ("heart_icon", (290, 40, 362, 114)),
    ("save_button", (398, 58, 522, 102)),
    ("password_field", (398, 138, 562, 182)),
)


def run_caption_probe(image) -> dict:
    status = captioner_status()
    out: dict = {
        "model": "icon_caption/model.safetensors",
        "license": status["license"],
        "status": status,
        "ran": False,
    }
    if not status["available"]:
        out["reason"] = status["reason"]
        return out

    captioner = Florence2Captioner()
    desc_before = captioner.describe()
    crops = []
    captions_produced = 0
    for name, box in CROPS:
        crop = image.crop(box)
        t0 = time.perf_counter()
        caption = captioner.caption(crop)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if caption:
            captions_produced += 1
        crops.append(
            {
                "name": name,
                "crop_bbox": list(box),
                "crop_size": [crop.width, crop.height],
                "caption": caption,
                "redacted": caption == MASK,
                "elapsed_ms": round(elapsed_ms, 1),
            }
        )
    desc_after = captioner.describe()
    # Deterministic redaction boundary checks (not model output).
    redaction_checks = {
        text: sanitize_caption(text)
        for text in (
            "Password field",
            "Enter verification code",
            "Credit card number",
            "Payment details",
            "支付密码",
            "A blue play button",
        )
    }
    out.update(
        {
            "ran": True,
            "device": "cpu",
            "loaded_before": desc_before["loaded"],
            "loaded_after": desc_after["loaded"],
            "captions": crops,
            "captions_produced": captions_produced,
            "redaction_checks": redaction_checks,
            "redaction_ok": bool(
                all(redaction_checks[t] == MASK for t in redaction_checks if t != "A blue play button")
                and redaction_checks["A blue play button"] == "A blue play button"
            ),
            "total_caption_ms": round(sum(c["elapsed_ms"] for c in crops), 1),
        }
    )
    return out


def run_detector_probe(image) -> dict:
    detector = OmniParserV3Detector()
    desc = detector.describe()
    out: dict = {
        "available": desc["available"],
        "reason": desc["reason"],
        "captioner_available": (desc.get("captioner") or {}).get("available"),
        "ran": False,
    }
    if not desc["available"]:
        return out
    t0 = time.perf_counter()
    regions = detector.detect(image, origin=(0, 0), max_regions=3)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    labels = [r.label for r in regions]
    out.update(
        {
            "ran": True,
            "device": "cpu",
            "max_regions": 3,
            "elapsed_ms": round(elapsed_ms, 1),
            "region_count": len(regions),
            "regions": [r.as_dict() for r in regions],
            "labels": labels,
            "using_auto_captioner": bool(
                desc.get("captioner", {}).get("auto_integration")
                and any(label != "icon" for label in labels)
            ),
            "non_generic_caption_count": sum(1 for label in labels if label != "icon"),
        }
    )
    return out


def build_evidence() -> dict:
    model_dir = default_model_dir()
    evidence: dict = {
        "date": "2026-12-24",
        "kind": "omniparser-v3-mit-florence2-icon-captioner-probe",
        "probe_script": str(pathlib.Path(__file__).resolve().relative_to(ROOT)).replace("\\", "/"),
        "policy": fc.POLICY,
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "executable": sys.executable,
        },
        "packages": _package_versions(),
        "model_dir": str(model_dir),
        "model_dir_sizes": _file_sizes(model_dir) if model_dir.is_dir() else [],
        "expected_files": {
            name: {
                "size": spec["size"],
                "sha256": spec["sha256"],
                "role": spec["label"],
                "source": spec["source"],
            }
            for name, spec in fc._spec_table().items()
        },
        "captioner_status": captioner_status(),
    }
    evidence["license_verification"] = verify_license()
    evidence["weights_and_files"] = fc.files_status()
    evidence["runtime"] = fc.runtime_status()
    evidence["provenance"] = evidence["captioner_status"]["provenance"]

    image = build_synthetic_image()
    evidence["synthetic_image"] = {
        "width": image.width,
        "height": image.height,
        "rgb_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
        "content": "in-memory drawn play button, gear cog, red heart, Save button and Password field",
        "note": "generated in memory for this probe; raw image is never saved or uploaded",
    }
    caption_probe = run_caption_probe(image)
    evidence["caption_probe"] = caption_probe
    evidence["detector_with_auto_captioner"] = run_detector_probe(image)

    lic_ok = bool(evidence["license_verification"].get("verified"))
    files_ok = bool(evidence["weights_and_files"].get("verified"))
    rt_ok = bool(evidence["runtime"].get("installed"))
    caps_ok = bool(caption_probe.get("ran") and caption_probe.get("captions_produced", 0) >= 2)
    redaction_ok = bool(caption_probe.get("redaction_ok"))
    if lic_ok and files_ok and rt_ok and caps_ok and redaction_ok:
        evidence["status"] = "pass"
    else:
        evidence["status"] = "blocked"
        evidence["blocked_reasons"] = [
            reason
            for ok, reason in (
                (lic_ok, "license provenance verification failed/incomplete"),
                (files_ok, "local pinned file verification failed"),
                (rt_ok, "torch/transformers runtime deps missing"),
                (caps_ok, "real captions were not produced"),
                (redaction_ok, "sensitive caption redaction check failed"),
            )
            if not ok
        ]
    evidence["limits"] = [
        "Synthetic in-memory shapes only; not a real third-party app screenshot benchmark",
        "Crops are resized to 64x64 before the processor to match upstream OmniParser icon captioning",
        "CPU float32 timings measured on this machine; model is lazy-loaded on first caption",
        "icon_caption weights are MIT; tokenizer/processor/modeling code comes from MIT-licensed microsoft/Florence-2-base-ft whose Python source headers also carry Apache-2.0 notices",
        "Auto-attachment in OmniParserV3Detector only happens on the real detector path (verified weights, non-injected inference); caller-injected callables and test mocks are unchanged and absent weights/deps fall back to 'icon'",
        "No cloud/network is used at caption runtime; local_files_only=True and config auto_map resolves to the pinned local modules",
        "Fallback/Gateway wiring (fallback.py/gateway.py) was not modified in this round; detector-level integration is live when captioner assets + deps exist",
    ]
    return evidence


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    evidence = build_evidence()
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if evidence.get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
