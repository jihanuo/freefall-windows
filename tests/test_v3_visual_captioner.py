"""Unit tests for the optional MIT Florence-2 ``icon_caption`` captioner.

Offline only: no real weights, no network, no torch/transformers required.
Real-weight acceptance evidence lives in
``scripts/acceptance/v3_florence_captioner_probe.py`` and
``docs/v3/runs/v3-florence-captioner-2026-12-24.json``.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from freefall.computer_use.visual import florence_captioner as fc
from freefall.computer_use.visual.detector import VisualRegion, detect_regions, omniparser_v3_status
from freefall.computer_use.visual.florence_captioner import (
    CAPTIONER_NAME,
    CAPTION_SENSITIVE_RE,
    MODEL_FILENAME,
    MODEL_LICENSE,
    MODEL_LICENSE_SHA256,
    MODEL_SHA256,
    MODEL_SIZE_BYTES,
    REQUIRED_RUNTIME,
    SUPPORT_FILES,
    Florence2Captioner,
    captioner_status,
    files_status,
    is_sensitive_caption,
    sanitize_caption,
)
from freefall.computer_use.visual.icon_detector import (
    IMGSZ,
    OmniParserV3Detector,
    captioner_status as detector_captioner_status,
)
from freefall.computer_use.visual.ocr import MASK, SENSITIVE_TEXT_RE


# ------------------------------------------------------------------ helpers

def _stub_captioner_dir(tmp_path: Path) -> Path:
    root = tmp_path / "icon_caption"
    root.mkdir(parents=True, exist_ok=True)
    for name in (MODEL_FILENAME, "config.json", "generation_config.json", "LICENSE", *SUPPORT_FILES):
        (root / name).write_bytes(b"unit-test-stub-not-real-model-file")
    return root


def _zero_outputs(imgsz: int = IMGSZ):
    out = []
    for stride in (8, 16, 32):
        grid = imgsz // stride
        out.append(np.full((1, 1, grid, grid), -10.0, dtype=np.float32))
        out.append(np.zeros((1, 4, grid, grid), dtype=np.float32))
    return out


def _set_box(outputs, stride_index: int, row: int, col: int, ltrb, logit: float):
    outputs[2 * stride_index][0, 0, row, col] = float(logit)
    for channel, value in enumerate(ltrb):
        outputs[2 * stride_index + 1][0, channel, row, col] = float(value)


# ---------------------------------------------------------------- constants

def test_captioner_provenance_constants_are_pinned():
    import tempfile

    with tempfile.TemporaryDirectory(prefix="captioner-stub-") as tmp:
        status = captioner_status(Path(tmp) / "absent", verify_sha256=False)
    assert MODEL_LICENSE == "MIT"
    assert MODEL_SIZE_BYTES == 1083916964
    assert MODEL_SHA256 == "01b934b0fe2d07b181e2d07752f16ae27c9d0ea88ddffe13a9a003aa9680f233"
    assert MODEL_LICENSE_SHA256 == "d9a1b1e30d633d5732ea18e3cba9538d293ebc53e1a9e4e96ab739e0c5c4f1cb"
    assert fc.SUPPORT_REPO_ID == "microsoft/Florence-2-base-ft"
    assert fc.SUPPORT_FILES["florence2_base_ft_LICENSE"]["license"] is True
    assert all(len(info["sha256"]) == 64 for info in SUPPORT_FILES.values())
    assert all(len(info["sha256"]) == 64 for info in fc._spec_table().values())
    assert all("agpl" not in url.lower() for url in fc.MODEL_URLS)
    assert all("icon_detect" not in url for url in fc.MODEL_URLS)
    assert "AGPL" in fc.POLICY
    assert status["license"] == "MIT"
    assert status["provenance"]["old_agpl_icon_detect_used"] is False
    assert status["cloud_upload"] is False
    assert status["network_required_at_runtime"] is False


# --------------------------------------------------------------- sanitizing

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("  A blue Save button  ", "A blue Save button"),
        ("<CAPTION> A red circle </CAPTION>", "A red circle"),
        ("What does the image describe? A gear icon", "A gear icon"),
        ("Password field", MASK),
        ("Enter your passcode", MASK),
        ("Enter verification code", MASK),
        ("Credit card number input", MASK),
        ("Payment details button", MASK),
        ("支付密码", MASK),
        ("   ", ""),
        (None, ""),
    ],
)
def test_sanitize_caption_cleans_and_redacts(raw, expected):
    assert sanitize_caption(raw) == expected


def test_sanitize_caption_caps_length_at_word_boundary():
    raw = "This is a very long caption " * 10
    out = sanitize_caption(raw, max_chars=40)
    assert 0 < len(out) <= 40
    assert not out.endswith(" ")
    assert raw.startswith(out)
    assert len(sanitize_caption(raw)) <= 80


def test_sensitive_pattern_is_superset_of_ocr_mask():
    assert CAPTION_SENSITIVE_RE.pattern.count(SENSITIVE_TEXT_RE.pattern) == 1
    for text in ("password", "CVV", "验证码", "credit card", "payment", "wallet"):
        assert is_sensitive_caption(text), text
    assert not is_sensitive_caption("a blue play button")


# ------------------------------------------------------------------ status

def test_files_status_missing_and_stub_existence_only(tmp_path):
    missing = files_status(tmp_path / "absent", verify_sha256=False)
    assert missing["verified"] is False
    assert MODEL_FILENAME in missing["missing"]
    assert "model.safetensors" in (missing["weights"]["path"] or "")

    stub = _stub_captioner_dir(tmp_path)
    status = files_status(stub, verify_sha256=False)
    assert status["verified"] is True
    assert status["verification"].startswith("existence-only")
    assert status["missing"] == [] and status["failed"] == []

    # Real verification rejects the stub sizes/hashes.
    real = files_status(stub, verify_sha256=True)
    assert real["verified"] is False
    assert real["failed"]
    assert any("expected_size" in k for k in real["weights"])


def test_captioner_status_reports_missing_weights_and_missing_runtime(tmp_path, monkeypatch):
    fake_runtime_ok = {"runtime": "injected", "installed": True, "missing": [], "packages": {}, "device": "cpu"}
    fake_runtime_missing = {
        "runtime": "torch-cpu",
        "installed": False,
        "missing": list(REQUIRED_RUNTIME),
        "packages": {},
        "device": "cpu",
    }

    absent = captioner_status(tmp_path / "absent", verify_sha256=False, runtime=fake_runtime_ok)
    assert absent["available"] is False
    assert "weights not installed" in (absent["reason"] or "")
    assert absent["license"] == "MIT"

    stub = _stub_captioner_dir(tmp_path)
    no_rt = captioner_status(stub, verify_sha256=False, runtime=fake_runtime_missing)
    assert no_rt["available"] is False
    assert "runtime deps" in (no_rt["reason"] or "")
    assert "torch" in (no_rt["reason"] or "")

    ok = captioner_status(stub, verify_sha256=False, runtime=fake_runtime_ok)
    assert ok["available"] is True and ok["reason"] is None
    assert ok["prompt"] == "<CAPTION>" and ok["device"] == "cpu"
    assert ok["provenance"]["folder"] == "icon_caption"


def test_captioner_status_licence_text_must_be_mit(tmp_path):
    root = _stub_captioner_dir(tmp_path)
    (root / "LICENSE").write_text("GPL-3.0 not mit", encoding="utf-8")
    status = files_status(root, verify_sha256=True)
    assert status["license"]["is_mit_license"] is False
    assert status["verified"] is False


# ---------------------------------------------------------------- captioner

def test_florence2_captioner_injected_callable_lazy_and_sanitized(tmp_path):
    stub = _stub_captioner_dir(tmp_path)
    seen = []

    def fake_inference(image):
        seen.append(image.size)
        return "  <CAPTION>  Save button  </CAPTION> "

    cap = Florence2Captioner(model_dir=stub, verify_sha256=False, inference=fake_inference)
    info = cap.describe()
    assert info["available"] is True
    assert info["loaded"] is False and info["lazy_load"] is True
    assert info["inference"] == "injected"
    assert cap.available() is True
    assert cap.caption(Image.new("RGB", (30, 10), (1, 2, 3))) == "Save button"
    assert seen == [(30, 10)]
    # Lazy mock path never loads torch/transformers or touches the stub model.
    assert cap._model is None and cap._processor is None

    masked = Florence2Captioner(
        model_dir=stub, verify_sha256=False, inference=lambda image: "Password field"
    )
    assert masked.caption(Image.new("RGB", (16, 16))) == MASK
    assert masked(Image.new("RGB", (16, 16))) == MASK
    raisey = Florence2Captioner(
        model_dir=stub, verify_sha256=False, inference=lambda image: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    with pytest.raises(RuntimeError, match="boom"):
        raisey.caption(Image.new("RGB", (16, 16)))


def test_florence2_captioner_unavailable_does_not_load(tmp_path, monkeypatch):
    stub = _stub_captioner_dir(tmp_path)
    monkeypatch.setattr(
        fc,
        "runtime_status",
        lambda: {
            "runtime": "torch-cpu",
            "installed": False,
            "missing": ["torch", "transformers"],
            "packages": {},
            "device": "cpu",
        },
    )
    cap = Florence2Captioner(model_dir=stub, verify_sha256=False)
    assert cap.available() is False
    assert cap._model is None
    with pytest.raises(RuntimeError, match="not available"):
        cap.caption(Image.new("RGB", (16, 16)))


# --------------------------------------------------------------- detector

def test_detector_uses_florence_captioner_and_masks_sensitive_labels(tmp_path):
    stub_weights = tmp_path / "model.pt"
    stub_weights.write_bytes(b"unit-test-stub")
    captioner_root = _stub_captioner_dir(tmp_path)
    outputs = _zero_outputs(IMGSZ)
    # 320x200 -> scale 4; stride 8 cell (12,12) -> local box (10,20,40,30).
    _set_box(outputs, 0, 12, 12, (7.5, 2.5, 7.5, 2.5), logit=5.0)
    # stride 8 cell (35,59) -> local box (100,50,140,90).
    _set_box(outputs, 0, 35, 59, (9.5, 10.5, 10.5, 9.5), logit=4.0)
    calls = []

    def fake_inference(canvas, imgsz):
        return outputs

    def fake_caption(crop):
        calls.append(crop.size)
        if crop.size == (30, 10):
            return "  <CAPTION> Save button </CAPTION>"
        return "Credit card number field"

    cap = Florence2Captioner(model_dir=captioner_root, verify_sha256=False, inference=fake_caption)
    detector = OmniParserV3Detector(
        model_path=stub_weights,
        inference=fake_inference,
        verify_weights=False,
        captioner=cap,
    )
    assert detector.available() is True
    regions = detector.detect(Image.new("RGB", (320, 200), (240, 240, 240)), origin=(100, 200))
    assert calls == [(30, 10), (40, 40)]
    assert [r.label for r in regions] == ["Save button", MASK]
    assert regions[0].semantic_names == ("save", "button")
    assert regions[1].sensitive is True and regions[1].semantic_names == ()
    assert regions[1].bbox == (200, 250, 40, 40)
    info = detector.describe()
    assert info["captioner"]["available"] is True
    assert info["captioner"]["component"] == "florence2-icon-caption"
    assert info["captioner"]["license"] == "MIT"


def test_detector_default_without_captioner_stays_generic_icon(tmp_path):
    stub_weights = tmp_path / "model.pt"
    stub_weights.write_bytes(b"unit-test-stub")
    outputs = _zero_outputs(IMGSZ)
    _set_box(outputs, 0, 12, 12, (7.5, 2.5, 7.5, 2.5), logit=5.0)
    detector = OmniParserV3Detector(
        model_path=stub_weights,
        inference=lambda canvas, imgsz: outputs,
        verify_weights=False,
    )
    regions = detector.detect(Image.new("RGB", (320, 200), (240, 240, 240)))
    assert len(regions) == 1
    assert regions[0].label == "icon" and regions[0].semantic_names == () and not regions[0].sensitive
    # Injected/mocked test paths never auto-attach the real captioner.
    assert detector._resolve_captioner() is None
    info = detector.describe()
    assert info["captioner"]["auto_integration"] is False


def test_detector_falls_back_when_captioner_raises_or_returns_empty(tmp_path):
    stub_weights = tmp_path / "model.pt"
    stub_weights.write_bytes(b"unit-test-stub")
    captioner_root = _stub_captioner_dir(tmp_path)
    outputs = _zero_outputs(IMGSZ)
    _set_box(outputs, 0, 12, 12, (7.5, 2.5, 7.5, 2.5), logit=5.0)

    def boom(crop):
        raise RuntimeError("model error")

    empty = Florence2Captioner(model_dir=captioner_root, verify_sha256=False, inference=lambda crop: "   ")
    exploding = Florence2Captioner(model_dir=captioner_root, verify_sha256=False, inference=boom)
    for cap in (empty, exploding):
        detector = OmniParserV3Detector(
            model_path=stub_weights,
            inference=lambda canvas, imgsz: outputs,
            verify_weights=False,
            captioner=cap,
        )
        regions = detector.detect(Image.new("RGB", (320, 200), (240, 240, 240)))
        assert len(regions) == 1 and regions[0].label == "icon"


def test_omniparser_status_captioner_uses_isolated_dir_and_default_detector_path_unchanged(monkeypatch, tmp_path):
    monkeypatch.setenv("AIVELA_OMNIPARSER_V3_MODEL", str(tmp_path / "missing.pt"))
    monkeypatch.setenv("AIVELA_OMNIPARSER_V3_CAPTIONER_DIR", str(tmp_path / "missing-captioner"))
    status = omniparser_v3_status()
    assert status["available"] is False
    assert status["captioner"]["name"] == CAPTIONER_NAME
    assert status["captioner"]["available"] is False
    assert status["captioner"]["license"] == "MIT"
    assert status["captioner"]["weights_bytes"] == MODEL_SIZE_BYTES
    assert status["captioner"]["provenance"]["old_agpl_icon_detect_used"] is False
    delegated = detector_captioner_status(tmp_path / "missing-captioner")
    assert delegated["available"] is False and delegated["license"] == "MIT"


def test_detect_regions_still_accepts_captioner_backed_icon_detector(tmp_path):
    class _FakeOcr:
        name = "fake-ocr"

        def available(self):
            return True

        def recognize(self, image, *, origin=(0, 0), max_lines=80):
            return []

    class _FakeIconDetector:
        name = "omniparser-icon_detect_v3"

        def available(self):
            return True

        def detect(self, image, *, origin=(0, 0), max_regions=40):
            return [
                VisualRegion(
                    "icon_1", "icon", "Save button", (origin[0] + 1, origin[1] + 2, 10, 10), 0.9,
                    self.name, semantic_names=("save", "button"),
                )
            ]

    combined = detect_regions(
        Image.new("RGB", (40, 40), (200, 200, 200)), _FakeOcr(), origin=(5, 6), icon_detector=_FakeIconDetector()
    )
    assert len(combined) == 1
    assert combined[0].kind == "icon" and combined[0].label == "Save button"
    assert combined[0].coordinate_space == "global_physical_px"


def test_stub_hash_helper_matches_hashlib(tmp_path):
    path = tmp_path / "x.bin"
    path.write_bytes(b"abc")
    assert fc._sha256_cached(path) == hashlib.sha256(b"abc").hexdigest()
