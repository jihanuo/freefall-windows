#!/usr/bin/env python3
"""V3 WP-C probe: MIT OmniParser v3 ``icon_detect_v3`` availability + real run.

Checks (never fabricates):

1. Network reachability of HuggingFace, hf-mirror, ModelScope, GitHub, PyPI and
   the PyTorch CPU wheel index (range requests only; no weight download here).
2. Upstream license provenance: fetches ``icon_detect_v3/LICENSE`` and the
   model card from the official Microsoft ModelScope mirror, verifies the MIT
   license text + pinned LICENSE SHA-256, and confirms the model card marks
   ``icon_detect`` (YOLOv8) AGPL-3.0 while ``icon_detect_v3`` (YOLOv9-E) and
   ``icon_caption`` are MIT. The AGPL ``icon_detect`` folder is never touched.
3. Local weight file verification (size + SHA-256 pinned to upstream).
4. If verified weights + the TorchScript runtime are present, runs a tiny real
   CPU inference on an in-memory synthetic image (never saved) and reports the
   actual regions, timings, and origin-shift coordinate check.

Weights are not downloaded by this script; see ``MODEL_URLS`` /
``docs/v3/runs/v3-omniparser-probe-2026-12-24.json`` for the acquisition URL
and verified hash. Run with the inference environment, e.g.:

  PYTHONPATH=D:/aivela/src D:/aivela/.venv/Scripts/python.exe \
      scripts/acceptance/v3_omniparser_probe.py
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import pathlib
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use.visual.detector import omniparser_v3_status  # noqa: E402
from freefall.computer_use.visual.icon_detector import (  # noqa: E402
    IMGSZ,
    MODEL_LICENSE_SHA256,
    MODEL_SHA256,
    MODEL_SIZE_BYTES,
    OmniParserV3Detector,
    default_model_path,
    model_weights_status,
)

DEFAULT_OUT = ROOT / "docs" / "v3" / "runs" / "v3-omniparser-probe-2026-12-24.json"

MODELSCOPE_BASE = "https://www.modelscope.cn/api/v1/models/microsoft/OmniParser-v2.0/repo"
PROBES = (
    ("huggingface_icon_detect_v3_model_pt", "https://huggingface.co/microsoft/OmniParser-v2.0/resolve/main/icon_detect_v3/model.pt", 8),
    ("hf_mirror_icon_detect_v3_model_pt", "https://hf-mirror.com/microsoft/OmniParser-v2.0/resolve/main/icon_detect_v3/model.pt", 8),
    ("modelscope_icon_detect_v3_files_api", f"{MODELSCOPE_BASE}/files?Revision=master&Root=icon_detect_v3", 15),
    ("modelscope_icon_detect_v3_model_pt", f"{MODELSCOPE_BASE}?Revision=master&FilePath=icon_detect_v3/model.pt", 15),
    ("modelscope_icon_detect_v3_license", f"{MODELSCOPE_BASE}?Revision=master&FilePath=icon_detect_v3%2FLICENSE", 15),
    ("hf_mirror_icon_detect_v3_license", "https://hf-mirror.com/microsoft/OmniParser-v2.0/resolve/main/icon_detect_v3/LICENSE", 8),
    ("github_microsoft_omniparser", "https://github.com/microsoft/OmniParser", 8),
    ("pypi_simple_torch", "https://pypi.org/simple/torch/", 8),
    ("pytorch_cpu_index", "https://download.pytorch.org/whl/cpu/", 8),
    ("pytorch_cpu_torch_2_9_1_cp312_win_whl", "https://download.pytorch.org/whl/cpu/torch-2.9.1%2Bcpu-cp312-cp312-win_amd64.whl", 8),
    ("example_com", "https://example.com", 8),
)

LICENSE_URL = f"{MODELSCOPE_BASE}?Revision=master&FilePath=icon_detect_v3%2FLICENSE"
MODEL_CARD_URL = f"{MODELSCOPE_BASE}?Revision=master&FilePath=README.md"
HF_MIRROR_LICENSE_URL = "https://hf-mirror.com/microsoft/OmniParser-v2.0/resolve/main/icon_detect_v3/LICENSE"


def _http_get(url: str, timeout_s: float, *, max_bytes: int | None = None, range_first: int | None = None) -> tuple[int, bytes, dict]:
    headers = {"User-Agent": "aivela-v3-omniparser-probe/1.0"}
    if range_first is not None:
        headers["Range"] = f"bytes=0-{int(range_first) - 1}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        if max_bytes is None:
            data = resp.read()
        else:
            data = resp.read(max_bytes)
        return int(resp.status), data, dict(resp.headers.items())


def _probe(entry: tuple[str, str, float]) -> dict:
    name, url, timeout_s = entry
    t0 = time.perf_counter()
    out = {"name": name, "url": url, "timeout_s": timeout_s}
    try:
        status, data, headers = _http_get(url, timeout_s, max_bytes=1024, range_first=1024)
        out.update(
            {
                "ok": True,
                "http_status": status,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "bytes_read": len(data),
                "content_length": headers.get("Content-Length"),
                "content_range": headers.get("Content-Range"),
            }
        )
    except Exception as exc:  # noqa: BLE001
        out.update(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        )
    return out


def probe_network() -> list[dict]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(PROBES)) as pool:
        return list(pool.map(_probe, PROBES))


def verify_license() -> dict:
    result: dict = {
        "expected_license": "MIT",
        "expected_license_sha256": MODEL_LICENSE_SHA256,
        "agpl_icon_detect_downloaded_or_used": False,
    }
    # Primary license text from the official Microsoft ModelScope mirror.
    try:
        status, raw, _headers = _http_get(LICENSE_URL, 15, max_bytes=16384)
        text = raw.decode("utf-8", errors="replace")
        digest = hashlib.sha256(raw).hexdigest()
        result["license_fetch"] = {
            "url": LICENSE_URL,
            "http_status": status,
            "bytes": len(raw),
            "sha256": digest,
            "sha256_matches_pinned": digest == MODEL_LICENSE_SHA256,
            "first_line": text.splitlines()[0].strip() if text else "",
            "contains_mit_license_text": "MIT License" in text,
            "contains_microsoft_copyright": "Copyright (c) Microsoft Corporation." in text,
            "contains_permission_grant": "Permission is hereby granted, free of charge" in text,
            "text": text,
        }
    except Exception as exc:  # noqa: BLE001
        result["license_fetch"] = {"url": LICENSE_URL, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    # Cross-check the same LICENSE on the hf-mirror.
    try:
        status, raw, _headers = _http_get(HF_MIRROR_LICENSE_URL, 8, max_bytes=16384)
        digest = hashlib.sha256(raw).hexdigest()
        result["license_cross_check"] = {
            "url": HF_MIRROR_LICENSE_URL,
            "http_status": status,
            "bytes": len(raw),
            "sha256": digest,
            "matches_primary": digest == (result.get("license_fetch") or {}).get("sha256"),
            "sha256_matches_pinned": digest == MODEL_LICENSE_SHA256,
        }
    except Exception as exc:  # noqa: BLE001
        result["license_cross_check"] = {"url": HF_MIRROR_LICENSE_URL, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    # Model card license section: icon_detect_v3 + icon_caption are MIT; old
    # icon_detect is AGPL-3.0 (never used).
    try:
        status, raw, _headers = _http_get(MODEL_CARD_URL, 15, max_bytes=32768)
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        table_rows = [line.strip() for line in lines if line.strip().startswith("| `icon_")]
        key_lines = [
            line.strip()
            for line in lines
            if any(token in line for token in ("icon_detect_v3", "AGPL-3.0", "MIT licensed"))
            and len(line.strip()) > 0
        ][:12]
        result["model_card"] = {
            "url": MODEL_CARD_URL,
            "http_status": status,
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "license_table_rows": table_rows,
            "mentions_icon_detect_v3": "icon_detect_v3" in text,
            "mentions_mit": "MIT" in text,
            "mentions_agpl_3_0": "AGPL-3.0" in text,
            "v3_row_is_mit": any("`icon_detect_v3`" in row and "| MIT |" in row for row in table_rows),
            "old_row_is_agpl": any("`icon_detect`" in row and "AGPL-3.0" in row for row in table_rows),
            "key_excerpt_lines": key_lines,
        }
    except Exception as exc:  # noqa: BLE001
        result["model_card"] = {"url": MODEL_CARD_URL, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    lf = result.get("license_fetch") or {}
    mc = result.get("model_card") or {}
    result["verified"] = bool(
        lf.get("sha256_matches_pinned")
        and lf.get("contains_mit_license_text")
        and lf.get("contains_microsoft_copyright")
        and mc.get("v3_row_is_mit")
        and mc.get("old_row_is_agpl")
    )
    return result


def build_synthetic_image():
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (640, 360), (245, 245, 245))
    draw = ImageDraw.Draw(image)
    draw.rectangle([40, 40, 100, 100], fill=(30, 30, 30))
    draw.ellipse([140, 40, 200, 100], fill=(20, 120, 200))
    draw.polygon([(260, 100), (290, 40), (320, 100)], fill=(200, 60, 60))
    draw.rectangle([400, 60, 520, 100], outline=(0, 0, 0), width=2)
    draw.text((420, 70), "Save", fill=(0, 0, 0))
    return image


def run_inference_probe(image, *, origin_shift=(100, 200), max_regions: int = 20) -> dict:
    detector = OmniParserV3Detector()
    status = detector.describe()
    out: dict = {
        "model": "icon_detect_v3/model.pt",
        "license": status["license"],
        "imgsz": detector.imgsz,
        "conf_threshold": detector.conf_threshold,
        "iou_threshold": detector.iou_threshold,
        "runtime": status["runtime"],
        "captioner": status["captioner"],
        "origin_tested": list(origin_shift),
    }
    if not status["available"]:
        out.update({"ran": False, "reason": status["reason"]})
        return out

    t0 = time.perf_counter()
    cold = detector.detect(image, origin=(0, 0), max_regions=max_regions)
    cold_ms = (time.perf_counter() - t0) * 1000.0
    t1 = time.perf_counter()
    warm = detector.detect(image, origin=origin_shift, max_regions=max_regions)
    warm_ms = (time.perf_counter() - t1) * 1000.0

    ox, oy = int(origin_shift[0]), int(origin_shift[1])
    w, h = image.size
    shifted = [
        (
            (r.bbox[0] - ox, r.bbox[1] - oy, r.bbox[2], r.bbox[3]),
            round(float(r.confidence), 6),
        )
        for r in warm
    ]
    cold_cmp = [((r.bbox[0], r.bbox[1], r.bbox[2], r.bbox[3]), round(float(r.confidence), 6)) for r in cold]
    same_count = len(cold) == len(warm)
    origin_shift_verified = bool(same_count and shifted == cold_cmp)
    in_bounds = all(
        r.bbox[0] >= ox
        and r.bbox[1] >= oy
        and r.bbox[0] + r.bbox[2] <= ox + w
        and r.bbox[1] + r.bbox[3] <= oy + h
        and r.bbox[2] >= 2
        and r.bbox[3] >= 2
        for r in warm
    )
    out.update(
        {
            "ran": True,
            "device": "cpu",
            "cold_inference_ms": round(cold_ms, 1),
            "warm_inference_ms": round(warm_ms, 1),
            "note": "cold includes TorchScript load; warm is a second detect on the same image",
            "region_count": len(warm),
            "regions": [r.as_dict() for r in warm],
            "origin_shift_verified": origin_shift_verified,
            "all_bboxes_in_bounds": bool(in_bounds),
            "all_coordinate_space_global_physical_px": all(
                r.coordinate_space == "global_physical_px" for r in warm
            ),
            "labels_are_generic_icon_without_captioner": all(r.label == "icon" for r in warm),
        }
    )
    return out


def build_evidence() -> dict:
    import platform

    evidence: dict = {
        "date": "2026-12-24",
        "kind": "omniparser-v3-mit-detector-probe",
        "probe_script": str(pathlib.Path(__file__).resolve().relative_to(ROOT)).replace("\\", "/"),
        "policy": "only MIT icon_detect_v3; older AGPL icon_detect never downloaded or used",
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "executable": sys.executable,
            "repo_root": str(ROOT),
        },
    }
    evidence["network_probes"] = probe_network()
    evidence["license_verification"] = verify_license()
    evidence["weights"] = model_weights_status()
    evidence["omniparser_v3_status"] = omniparser_v3_status()
    evidence["expected_model"] = {
        "repo": "microsoft/OmniParser-v2.0",
        "folder": "icon_detect_v3",
        "filename": "model.pt",
        "size_bytes": MODEL_SIZE_BYTES,
        "sha256": MODEL_SHA256,
        "license": "MIT",
        "license_sha256": MODEL_LICENSE_SHA256,
        "default_path": str(default_model_path()),
        "model_urls": evidence["omniparser_v3_status"]["provenance"]["model_urls"],
    }
    evidence["captioner"] = evidence["omniparser_v3_status"]["captioner"]

    image = build_synthetic_image()
    evidence["synthetic_image"] = {
        "width": image.width,
        "height": image.height,
        "rgb_sha256": hashlib.sha256(image.tobytes()).hexdigest(),
        "content": "in-memory drawn rectangle, ellipse, triangle and outlined 'Save' text button",
        "note": "generated in memory for this probe; raw image is never saved or uploaded",
    }
    inference = run_inference_probe(image)
    evidence["inference"] = inference

    lic_ok = bool(evidence["license_verification"].get("verified"))
    weights_ok = bool(evidence["weights"].get("verified"))
    if inference.get("ran") and lic_ok and weights_ok:
        passed = bool(
            inference.get("region_count", 0) >= 3
            and inference.get("origin_shift_verified")
            and inference.get("all_bboxes_in_bounds")
            and inference.get("all_coordinate_space_global_physical_px")
        )
        evidence["status"] = "pass" if passed else "partial"
    else:
        evidence["status"] = "blocked"
    evidence["limits"] = [
        "Florence-2 icon_caption not installed (MIT, 1.09 GB model.safetensors exceeds the ~600 MB probe budget and needs transformers); real labels are generic 'icon'",
        "CPU-only TorchScript inference; timings above are measured on this machine",
        "Only a synthetic in-memory image is probed; no real third-party custom-drawn app is run",
        "Gated on verified local weights + torch; the freefall test venv has no torch, so omniparser_v3_status() reports available=false there",
        "Not yet wired into VisualFallback.locate/Gateway in this round (fallback.py/gateway.py outside allowed scope); detect_regions(icon_detector=...) is the integration seam",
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
