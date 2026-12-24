"""V3 WP-C OmniParser v3 unit tests (mocked inference only).

These tests cover the optional MIT ``icon_detect_v3`` detector interface:
raw-head decoding + NMS, VisualRegion conversion with a mocked captioner,
honest status gating, and OCR+icon combination in ``detect_regions``.
They never load real weights, never use the network, and are NOT acceptance
evidence; the real-weight probe lives in
``scripts/acceptance/v3_omniparser_probe.py`` and its run JSON under
``docs/v3/runs/``.
"""

from __future__ import annotations

import hashlib

import numpy as np
import pytest
from PIL import Image

from freefall.computer_use.visual.detector import (
    OcrRegionDetector,
    VisualRegion,
    detect_regions,
    omniparser_v3_status,
)
from freefall.computer_use.visual.icon_detector import (
    IMGSZ,
    MODEL_LICENSE,
    MODEL_SIZE_BYTES,
    OmniParserV3Detector,
    decode_raw_outputs,
    detector_status,
    letterbox_canvas,
    model_weights_status,
    nms_indices,
)
from freefall.computer_use.visual.ocr import OcrLine


# ------------------------------------------------------------------ helpers

def _grids(imgsz: int = IMGSZ):
    return [imgsz // stride for stride in (8, 16, 32)]


def _zero_outputs(imgsz: int = IMGSZ):
    out = []
    for grid in _grids(imgsz):
        # Background class logits are strongly negative (sigmoid << 0.05).
        out.append(np.full((1, 1, grid, grid), -10.0, dtype=np.float32))
        out.append(np.zeros((1, 4, grid, grid), dtype=np.float32))
    return out


def _set_box(outputs, stride_index: int, row: int, col: int, ltrb, logit: float):
    """Write one raw cell into the (cls_logits, ltrb) pair for a stride."""
    cls = outputs[2 * stride_index]
    box = outputs[2 * stride_index + 1]
    cls[0, 0, row, col] = float(logit)
    for channel, value in enumerate(ltrb):
        box[0, channel, row, col] = float(value)


def _drawn_image(w: int = 640, h: int = 360) -> Image.Image:
    from PIL import ImageDraw

    image = Image.new("RGB", (w, h), (245, 245, 245))
    draw = ImageDraw.Draw(image)
    draw.rectangle([40, 40, 100, 100], fill=(30, 30, 30))
    draw.ellipse([140, 40, 200, 100], fill=(20, 120, 200))
    draw.polygon([(260, 100), (290, 40), (320, 100)], fill=(200, 60, 60))
    draw.rectangle([400, 60, 520, 100], outline=(0, 0, 0), width=2)
    draw.text((420, 70), "Save", fill=(0, 0, 0))
    return image


# ------------------------------------------------------------------- decode

def test_decode_raw_outputs_sigmoid_clamps_and_nms():
    outputs = _zero_outputs(imgsz=128)
    # stride 8 (grid 16): cell row 2, col 3 -> centre (28, 20) px; box [24,16,36,28].
    _set_box(outputs, 0, 2, 3, (0.5, 0.5, 1.0, 1.0), logit=4.0)
    # stride 8: second distinct box in cell row 8, col 10 -> [80,64,88,72].
    _set_box(outputs, 0, 8, 10, (0.5, 0.5, 0.5, 0.5), logit=3.0)
    # stride 16 (grid 8): identical duplicate box, lower score -> removed by NMS.
    _set_box(outputs, 1, 1, 1, (0.0, 0.5, 0.75, 0.25), logit=2.0)
    # stride 32 (grid 4): below confidence threshold -> dropped.
    _set_box(outputs, 2, 0, 0, (0.5, 0.5, 0.5, 0.5), logit=-3.0)

    boxes = decode_raw_outputs(
        outputs, scale=1.0, width=320, height=200, conf_threshold=0.05, iou_threshold=0.45
    )
    assert len(boxes) == 2, boxes
    (first_box, first_score), (second_box, second_score) = boxes
    assert first_box == pytest.approx((24.0, 16.0, 36.0, 28.0), abs=1e-4)
    assert second_box == pytest.approx((80.0, 64.0, 88.0, 72.0), abs=1e-4)
    assert first_score == pytest.approx(1.0 / (1.0 + np.exp(-4.0)), abs=1e-6)
    assert second_score == pytest.approx(1.0 / (1.0 + np.exp(-3.0)), abs=1e-6)
    assert first_score > second_score

    # Letterbox scale division and clamping to the original image bounds.
    scaled = decode_raw_outputs(outputs, scale=2.0, width=20, height=18)
    assert scaled[0][0] == pytest.approx((12.0, 8.0, 18.0, 14.0), abs=1e-4)
    assert scaled[1][0] == pytest.approx((20.0, 18.0, 20.0, 18.0), abs=1e-4)

    # Lower confidence threshold picks the stride-32 box back up.
    low = decode_raw_outputs(outputs, scale=1.0, width=320, height=200, conf_threshold=0.01)
    assert len(low) == 3

    # Shape validation is explicit.
    with pytest.raises(ValueError):
        decode_raw_outputs(outputs[:4], scale=1.0, width=320, height=200)
    bad = _zero_outputs(imgsz=128)
    bad[0] = np.zeros((1, 2, 16, 16), dtype=np.float32)
    with pytest.raises(ValueError):
        decode_raw_outputs(bad, scale=1.0, width=320, height=200)


def test_nms_indices_keeps_highest_and_respects_threshold():
    boxes = np.array(
        [
            [0, 0, 10, 10],
            [1, 1, 11, 11],  # IoU ~0.68 with box 0
            [50, 50, 60, 60],  # disjoint
        ],
        dtype=np.float32,
    )
    scores = np.array([0.9, 0.8, 0.7], dtype=np.float32)
    assert nms_indices(boxes, scores, 0.45).tolist() == [0, 2]
    assert nms_indices(boxes, scores, 0.9).tolist() == [0, 1, 2]
    assert nms_indices(np.empty((0, 4), dtype=np.float32), np.empty((0,), dtype=np.float32), 0.45).tolist() == []


def test_letterbox_canvas_keeps_aspect_and_top_left_padding():
    image = Image.new("RGB", (320, 200), (255, 0, 0))
    canvas, scale, width, height = letterbox_canvas(image, 1280)
    assert (width, height) == (320, 200)
    assert scale == pytest.approx(4.0)
    assert canvas.shape == (1280, 1280, 3) and canvas.dtype == np.uint8
    assert tuple(canvas[0, 0]) == (255, 0, 0)  # resized region starts top-left
    assert tuple(canvas[1279, 1279]) == (114, 114, 114)  # bottom-right padding


# ------------------------------------------------------------------ detector

def test_detector_mock_inference_emits_regions_with_captions_and_origin():
    image = Image.new("RGB", (320, 200), (240, 240, 240))
    seen = {"canvas": None, "crops": []}
    outputs = _zero_outputs(IMGSZ)
    # Target local boxes (320x200 image, scale 4 -> canvas 1280):
    # (10,20)-(40,30) -> canvas (40,80)-(160,120), centre (100,100), cell (12,12) stride 8.
    _set_box(outputs, 0, 12, 12, (7.5, 2.5, 7.5, 2.5), logit=5.0)
    # (100,50)-(140,90) -> canvas (400,200)-(560,360), centre (476,284), cell (35,59).
    _set_box(outputs, 0, 35, 59, (9.5, 10.5, 10.5, 9.5), logit=4.0)

    def fake_inference(canvas, imgsz):
        seen["canvas"] = (tuple(canvas.shape), str(canvas.dtype), int(imgsz))
        return outputs

    def fake_captioner(crop):
        seen["crops"].append(crop.size)
        if crop.size == (30, 10):
            return "  Save  button "
        return "Password field"

    detector = OmniParserV3Detector(
        model_path=_stub_weight_file(),
        inference=fake_inference,
        verify_weights=False,
        captioner=fake_captioner,
    )
    # Fake-inference unit path: availability is gated on the injected runtime,
    # and verify_weights=False only skips the size/sha check for the stub file.
    assert detector.available() is True

    regions = detector.detect(image, origin=(100, 200), max_regions=10)
    assert seen["canvas"] == ((IMGSZ, IMGSZ, 3), "uint8", IMGSZ)
    assert seen["crops"] == [(30, 10), (40, 40)]
    assert len(regions) == 2
    save, secret = regions
    assert save.region_id == "icon_1" and save.kind == "icon"
    assert save.label == "Save button" and save.sensitive is False
    assert save.semantic_names == ("save", "button")
    assert save.bbox == (110, 220, 30, 10)
    assert save.source == "omniparser-icon_detect_v3"
    assert save.coordinate_space == "global_physical_px"
    assert save.confidence == pytest.approx(1.0 / (1.0 + np.exp(-5.0)), abs=1e-4)
    # Caption matching a sensitive pattern is redacted at the detector boundary.
    assert secret.label == "[redacted]" and secret.sensitive is True
    assert secret.semantic_names == ()
    assert secret.bbox == (200, 250, 40, 40)

    # Bound respected (highest score kept), and the default no-captioner path
    # emits generic "icon" labels instead of inventing semantics.
    one = detector.detect(image, origin=(100, 200), max_regions=1)
    assert len(one) == 1 and one[0].region_id == "icon_1" and one[0].label == "Save button"
    plain = OmniParserV3Detector(
        model_path=_stub_weight_file(), inference=fake_inference, verify_weights=False
    )
    generic = plain.detect(image)
    assert len(generic) == 2
    assert all(r.label == "icon" and r.semantic_names == () and not r.sensitive for r in generic)
    assert generic[0].bbox == (10, 20, 30, 10)  # origin defaults to (0, 0)

    info = detector.describe()
    assert info["available"] is True and info["license"] == MODEL_LICENSE
    assert info["inference"] == "injected"
    assert info["captioner"]["available"] is True and info["captioner"]["source"] == "caller-injected"
    assert info["weights"]["verification"].startswith("existence-only")
    assert "AGPL" in info["policy"]


def _stub_weight_file(tmp_path=None):
    import tempfile
    from pathlib import Path

    root = Path(tmp_path) if tmp_path is not None else Path(tempfile.mkdtemp(prefix="omniparser-stub-"))
    path = root / "model.pt"
    path.write_bytes(b"unit-test-stub-not-real-weights")
    return path


def test_detector_unavailable_without_verified_weights_and_never_raises_silently(tmp_path):
    missing = tmp_path / "missing" / "model.pt"
    detector = OmniParserV3Detector(model_path=missing)
    assert detector.available() is False
    info = detector.describe()
    assert info["available"] is False
    assert info["weights"]["present"] is False
    assert "weights not installed" in (info["reason"] or "")
    assert info["license"] == MODEL_LICENSE and info["policy"]
    with pytest.raises(RuntimeError, match="not available"):
        detector.detect(_drawn_image())

    # A wrong-size file fails verification before any hash/torch work.
    bogus = tmp_path / "bogus.pt"
    bogus.write_bytes(b"not the model")
    status = model_weights_status(bogus)
    assert status["present"] is True and status["size_ok"] is False
    assert status["verified"] is False and status["sha256"] is None
    assert status["expected_size"] == MODEL_SIZE_BYTES
    bogus_detector = OmniParserV3Detector(model_path=bogus)
    assert bogus_detector.available() is False
    assert "failed verification" in (bogus_detector.describe()["reason"] or "")


def test_status_honest_about_missing_weights_policy_and_license(monkeypatch, tmp_path):
    missing = tmp_path / "absent.pt"
    monkeypatch.setenv("AIVELA_OMNIPARSER_V3_MODEL", str(missing))
    status = omniparser_v3_status()
    assert status["available"] is False
    assert "icon_detect_v3" in status["name"]
    assert "AGPL" in status["policy"]
    assert status["license"] == MODEL_LICENSE
    assert status["weights"]["present"] is False
    assert status["reason"]
    assert status["provenance"]["old_agpl_icon_detect_used"] is False
    assert status["captioner"]["license"] == "MIT"
    assert status["captioner"]["available"] is False

    # Whatever the host environment has, availability must match the evidence.
    monkeypatch.delenv("AIVELA_OMNIPARSER_V3_MODEL", raising=False)
    host = omniparser_v3_status()
    if host["available"]:
        assert host["weights"]["verified"] is True
        assert host["runtime"]["installed"] is True
        assert host["reason"] is None
    else:
        assert host["reason"]
        assert host["weights"]["verified"] is False or host["runtime"]["installed"] is False
    # Explicit path status agrees with the helper.
    explicit = detector_status(missing)
    assert explicit["available"] is False and explicit["weights"]["path"] == str(missing)


# ------------------------------------------------------------ detect_regions

class _FakeOcr:
    name = "fake-ocr"

    def available(self):
        return True

    def describe(self):
        return {"engine": self.name, "available": True}

    def recognize(self, image, *, origin=(0, 0), max_lines=80):
        return [
            OcrLine("Status", (10, 20, 40, 12), 0.9),
            OcrLine("Run", (60, 20, 30, 12), 0.95),
        ][:max_lines]


class _FakeIconDetector:
    name = "fake-icon"

    def __init__(self, regions):
        self.regions = list(regions)
        self.calls = []

    def available(self):
        return True

    def detect(self, image, *, origin=(0, 0), max_regions=40):
        self.calls.append({"origin": origin, "max_regions": max_regions})
        return self.regions[:max_regions]


def test_detect_regions_combines_ocr_and_icons_within_bound_and_validates_space():
    image = _drawn_image(120, 80)
    icons = _FakeIconDetector([
        VisualRegion("icon_1", "icon", "gear", (10, 40, 20, 20), 0.8, "fake-icon"),
        VisualRegion("icon_2", "icon", "play", (50, 40, 20, 20), 0.7, "fake-icon"),
    ])
    combined = detect_regions(
        image, _FakeOcr(), origin=(10, 20), max_regions=3, icon_detector=icons
    )
    assert [r.source for r in combined] == ["ocr-text", "ocr-text", "fake-icon"]
    assert [r.kind for r in combined] == ["text", "text", "icon"]
    assert icons.calls == [{"origin": (10, 20), "max_regions": 1}]
    assert all(r.coordinate_space == "global_physical_px" for r in combined)

    # Default path is unchanged: OCR-only, OcrRegionDetector still works.
    ocr_only = detect_regions(image, _FakeOcr(), origin=(10, 20), max_regions=3)
    assert [r.label for r in ocr_only] == ["Status", "Run"]
    assert len(OcrRegionDetector(_FakeOcr()).detect(image)) == 2

    # Full OCR budget means the icon detector is not invoked.
    icons.calls.clear()
    full = detect_regions(image, _FakeOcr(), max_regions=2, icon_detector=icons)
    assert len(full) == 2 and icons.calls == []

    # A non-global region from any detector is rejected.
    bad = _FakeIconDetector([
        VisualRegion("bad", "icon", "x", (1, 1, 5, 5), 0.9, "fake-icon", coordinate_space="window_viewport"),
    ])
    with pytest.raises(ValueError, match="global_physical_px"):
        detect_regions(image, _FakeOcr(), max_regions=3, icon_detector=bad)


def test_provenance_constants_are_pinned():
    from freefall.computer_use.visual import icon_detector

    assert icon_detector.MODEL_SHA256 == "11c6cbb77f22569fab22d86c76407a83ec81ab89dbfe28279854822d6e3fb00c"
    assert icon_detector.MODEL_SIZE_BYTES == 281182680
    assert icon_detector.MODEL_LICENSE == "MIT"
    assert icon_detector.MODEL_LICENSE_SHA256 == "646f8936b8ddcd14e13e578ff6857e368780b0d1a4f6066bee89211923a373e2"
    assert len(hashlib.sha256(icon_detector.POLICY.encode()).hexdigest()) == 64
    assert all("icon_detect" in url or "OmniParser" in url for url in icon_detector.MODEL_URLS)
    assert all("agpl" not in url.lower() for url in icon_detector.MODEL_URLS)
