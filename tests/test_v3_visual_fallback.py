"""V3 WP-C visual fallback tests (shared Freefall + Aivela): coordinate
projection, authorized region capture, OCR redaction, Set-of-Marks, structured
fusion, and the Gateway visual_locate/visual_act write path (journal metadata
only, sensitive refusal, dispatch fence, OCR read-back verification)."""

from __future__ import annotations

import time

import pytest
from PIL import Image, ImageDraw

from freefall.computer_use import ComputerUseGateway, TaskContext
from freefall.computer_use.contracts import (
    COMPLETE,
    DriverCapabilities,
    SnapshotHandle,
    WindowInfo,
    WindowKey,
    WindowObservation,
)
from freefall.computer_use.gateway import TaskContext as GatewayTaskContext
from freefall.computer_use.visual import (
    Bounds,
    CaptureDenied,
    CaptureError,
    OcrLine,
    RapidOcrEngine,
    ScreenCapture,
    VisualFallback,
    build_marks,
    fuse_structured_and_visual,
    iou,
    point_in_bounds,
    render_marks,
    to_global_physical,
    to_window_viewport,
)
from freefall.computer_use.visual.coords import Bounds as VisualBounds
from freefall.computer_use.visual.detector import VisualRegion, omniparser_v3_status
from test_computer_use_v2 import run


# ------------------------------------------------------------------ coords

def test_coordinate_spaces_require_explicit_conversion():
    assert to_global_physical((10, 20, 30, 40), "global_physical_px").as_tuple() == (10, 20, 30, 40)
    # global DIP needs an explicit positive scale; 1.5x monitor.
    assert to_global_physical((10, 20, 30, 40), "global_dip", dpi_scale=1.5).as_tuple() == (15, 30, 45, 60)
    with pytest.raises(ValueError):
        to_global_physical((10, 20, 30, 40), "global_dip")
    with pytest.raises(ValueError):
        to_global_physical((10, 20, 30, 40), "global_dip", dpi_scale=0)
    # window viewport is relative to the captured window origin.
    assert to_global_physical((5, 6, 20, 10), "window_viewport", window_bounds=(100, 200, 300, 200)).as_tuple() == (105, 206, 20, 10)
    assert to_window_viewport((105, 206, 20, 10), (100, 200, 300, 200)).as_tuple() == (5, 6, 20, 10)
    with pytest.raises(ValueError):
        to_global_physical((5, 6, 20, 10), "window_viewport")
    # document logical requires an explicit transform.
    with pytest.raises(ValueError):
        to_global_physical((1, 2, 3, 4), "document_logical")
    out = to_global_physical((1, 2, 3, 4), "document_logical", transform=lambda b, s, t: (b.x + 10, b.y + 20, b.w, b.h))
    assert out.as_tuple() == (11, 22, 3, 4)
    with pytest.raises(ValueError):
        to_global_physical((1, 2, 3, 4), "nonsense")
    assert iou((0, 0, 10, 10), (5, 0, 10, 10)) == pytest.approx(50 / 150)
    assert point_in_bounds((5, 5), (0, 0, 10, 10)) and not point_in_bounds((10, 10), (0, 0, 10, 10))
    with pytest.raises(ValueError):
        Bounds(0, 0, -1, 5)


# ----------------------------------------------------------------- capture

def _sample_image(w=240, h=120):
    image = Image.new("RGB", (w, h), (240, 240, 235))
    draw = ImageDraw.Draw(image)
    draw.rectangle([10, 10, 80, 40], fill=(20, 100, 90))
    draw.rectangle([120, 60, 220, 105], fill=(30, 130, 200))
    return image


def test_capture_requires_authorization_and_rejects_blank_or_bad_size():
    grab = lambda rect: _sample_image(rect[2] - rect[0], rect[3] - rect[1])
    cap = ScreenCapture(grab=grab, dpi_scale=1.5)
    with pytest.raises(CaptureDenied):
        cap.capture_region((0, 0, 100, 100))
    with pytest.raises(CaptureDenied):
        cap.capture_region((0, 0, 100, 100), authorized="yes")  # only literal True
    res = cap.capture_region((50, 60, 100, 80), authorized=True)
    assert res.metadata.bounds == (50, 60, 100, 80)
    assert res.metadata.width == 100 and res.metadata.height == 80
    assert res.metadata.dpi_scale == 1.5 and len(res.metadata.sha256) == 64
    assert res.metadata.coordinate_space == "global_physical_px"
    assert res.image.size == (100, 80)
    with pytest.raises(CaptureError):
        cap.capture_region((0, 0, 4, 4), authorized=True)  # too small
    with pytest.raises(CaptureError):
        cap.capture_region((0, 0, 100000, 100000), authorized=True)  # pixel budget
    with pytest.raises(CaptureError):
        ScreenCapture(grab=lambda rect: _sample_image(10, 10)).capture_region((0, 0, 100, 80), authorized=True)
    blank = ScreenCapture(grab=lambda rect: Image.new("RGB", (80, 60), (0, 0, 0)))
    with pytest.raises(CaptureError, match="black|capture-excluded"):
        blank.capture_region((0, 0, 80, 60), authorized=True)


# --------------------------------------------------------------------- OCR

def test_rapidocr_engine_redacts_sensitive_text_and_maps_coordinates():
    captured = {}

    def fake_engine(arr):
        captured["shape"] = tuple(arr.shape)
        return (
            [
                [[[2, 4], [40, 4], [40, 14], [2, 14]], "  Run  ", 0.97],
                [[[2, 20], [90, 20], [90, 34], [2, 34]], "Password: hunter2", 0.99],
                [[[2, 40], [50, 40], [50, 50], [2, 50]], "too-weak", 0.10],
            ],
            [0.01, 0.01, 0.01],
        )

    engine = RapidOcrEngine(engine=fake_engine, min_confidence=0.5)
    lines = engine.recognize(_sample_image(), origin=(100, 200))
    assert captured["shape"][0] == 120 and captured["shape"][1] == 240
    assert len(lines) == 2  # low confidence dropped
    first, second = lines
    assert first.text == "Run" and first.bbox == (102, 204, 38, 10) and not first.sensitive
    assert second.sensitive is True and second.text == "[redacted]"
    assert "hunter2" not in second.text and "Password" not in second.text
    assert second.bbox == (102, 220, 88, 14)
    info = engine.describe()
    assert info["license"] == "Apache-2.0" and info["cloud_upload"] is False
    assert info["sensitive_redaction"] is True and info["available"] is True
    assert omniparser_v3_status()["available"] is False
    assert "icon_detect_v3" in omniparser_v3_status()["name"]


# ------------------------------------------------------------------- marks

def test_build_marks_bounds_dedupes_and_redacts_sensitive():
    regions = [
        VisualRegion("r1", "text", "Run", (100, 140, 60, 20), 0.95, "ocr-text"),
        VisualRegion("r2", "text", "Run", (101, 140, 60, 20), 0.80, "ocr-text"),  # duplicate
        VisualRegion("r3", "text", "Password", (100, 170, 80, 20), 0.90, "ocr-text", sensitive=True),
        VisualRegion("r4", "text", "Status", (100, 105, 50, 15), 0.92, "ocr-text"),
    ]
    marks = build_marks(regions, revision=7, max_marks=2)
    assert len(marks) == 2  # bounded
    assert [m.mark_id for m in marks] == ["m1", "m2"]
    assert marks[0].label == "Status"  # top-to-bottom order
    assert marks[0].bbox == (100, 105, 50, 15)
    # Sensitive region survives dedupe and is redacted; dedupe keeps higher confidence.
    all_marks = build_marks(regions, revision=7, max_marks=10)
    labels = [m.label for m in all_marks]
    assert labels.count("Run") == 1 and "Password" not in labels and "[redacted]" in labels
    sens = next(m for m in all_marks if m.sensitive)
    assert sens.label == "[redacted]" and sens.capture_revision == 7
    # Overlay renders without leaking the sensitive text.
    overlay = render_marks(_sample_image(), all_marks, origin=(100, 100))
    assert overlay.size == (240, 120) and overlay is not None


# ------------------------------------------------------------------ fusion

def test_fusion_prefers_structured_and_flags_visual_only_and_ambiguous():
    entities = [
        {"entity_id": "el_1", "name": "Run", "role": "Button", "frame": (100, 140, 70, 26), "actions": ["invoke"]},
        {"entity_id": "el_secret", "name": "Password", "role": "Edit", "frame": (100, 170, 90, 24), "secure": True},
    ]
    marks = build_marks([
        # overlaps el_1 well -> matched to structured
        VisualRegion("r1", "text", "Run", (105, 143, 58, 18), 0.95, "ocr-text"),
        # visual-only on a custom-drawn area
        VisualRegion("r2", "text", "Custom", (220, 110, 50, 18), 0.90, "ocr-text"),
        # sensitive redacted mark near the secure entity (secure entity itself excluded)
        VisualRegion("r3", "text", "Password", (105, 172, 70, 16), 0.90, "ocr-text", sensitive=True),
    ])
    run_mark = next(m for m in marks if m.label == "Run")
    fused = fuse_structured_and_visual(entities, marks)
    struct = [f for f in fused if f.source == "structured"]
    visuals = [f for f in fused if f.source == "visual"]
    assert len(struct) == 1 and struct[0].entity_id == "el_1"
    assert struct[0].mark_id == run_mark.mark_id and struct[0].match == "matched" and struct[0].confidence == 1.0
    assert all(f["entity_id"] != "el_secret" for f in [x.as_dict() for x in fused])
    visual_labels = sorted(f.label for f in visuals)
    assert "Custom" in visual_labels and "[redacted]" in visual_labels
    sens = next(f for f in visuals if f.sensitive)
    assert sens.label == "[redacted]" and "Password" not in sens.label and not sens.ambiguous
    # Two equally good marks for one structured entity => ambiguous, no auto-attach.
    m1, m2 = build_marks([
        VisualRegion("a", "text", "Go", (100, 100, 30, 20), 0.9, "ocr-text"),
        VisualRegion("b", "text", "Go", (110, 100, 30, 20), 0.9, "ocr-text"),
    ])
    assert m1.mark_id == "m1" and m2.mark_id == "m2"
    auto = fuse_structured_and_visual(
        [{"entity_id": "e", "name": "Go", "role": "Button", "frame": (100, 100, 40, 20), "actions": ["invoke"]}],
        [m1, m2],
    )
    cand = next(c for c in auto if c.source == "structured")
    assert cand.ambiguous is True and cand.mark_id is None


# ---------------------------------------------------------------- fallback

class FakeOcr:
    name = "fake-ocr"

    def __init__(self, lines):
        self.lines = list(lines)
        self.done = False
        self.typed = ""
        self.calls = 0

    def available(self):
        return True

    def describe(self):
        return {"engine": self.name, "available": True}

    def recognize(self, image, *, origin=(0, 0), max_lines=80):
        self.calls += 1
        out = [line for line in self.lines if not (line.text == "Done" and not self.done)]
        if self.done:
            out.append(OcrLine("Done", (110, 110, 50, 18), 0.96))
        if self.typed:
            out.append(OcrLine(f"Typed: {self.typed}", (125, 160, 100, 20), 0.95))
        return out


class FakeExecutor:
    name = "fake-executor"

    def __init__(self, ocr=None, allowed_point=None):
        self.available = lambda: True
        self.clicks = []
        self.typed = []
        self.ocr = ocr
        self.allowed_point = allowed_point

    def describe(self):
        return {"name": self.name, "available": True}

    def click(self, point, *, hwnd, pid, window_bounds):
        if self.allowed_point is not None and tuple(point) != tuple(self.allowed_point):
            raise AssertionError(f"unexpected click point {point}")
        self.clicks.append({"point": tuple(point), "hwnd": hwnd, "pid": pid, "bounds": tuple(window_bounds)})
        if self.ocr is not None:
            self.ocr.done = True
        return {"ok": True, "backend": "fake-mouse"}

    def type_text(self, text, *, hwnd, pid, window_bounds):
        self.typed.append({"text": text, "hwnd": hwnd, "pid": pid, "bounds": tuple(window_bounds)})
        if self.ocr is not None:
            self.ocr.typed = text
        return {"ok": True, "backend": "fake-keyboard", "typed_length": len(text)}


def make_visual(lines=None, executor=None, *, ttl_s=10.0, clock=None):
    lines = lines or [
        OcrLine("Status: Idle", (110, 105, 90, 14), 0.93),
        OcrLine("Run", (130, 140, 60, 20), 0.95),
        OcrLine("Password", (130, 170, 80, 20), 0.95, sensitive=True),
    ]
    ocr = FakeOcr(lines)
    ex = executor or FakeExecutor(ocr=ocr)
    grab = lambda rect: _sample_image(rect[2] - rect[0], rect[3] - rect[1])
    fallback = VisualFallback(
        capture=ScreenCapture(grab=grab, dpi_scale=1.0),
        ocr=ocr,
        executor=ex,
        ttl_s=ttl_s,
        clock=clock or time.monotonic,
    )
    return fallback, ocr, ex


class FakeIconDetector:
    name = "omniparser-icon_detect_v3"

    def available(self):
        return True

    def describe(self):
        return {"available": True, "engine": "fake-icon", "license": "MIT"}

    def detect(self, image, *, origin=(0, 0), max_regions=40):
        return [VisualRegion("icon_1", "icon", "icon",
                             (origin[0] + 60, origin[1] + 30, 40, 30), 0.9,
                             "omniparser-icon_detect_v3")]


def test_visual_fallback_optional_icon_detector_adds_icon_marks():
    fallback, ocr, ex = make_visual()
    fallback.icon_detector = FakeIconDetector()
    session = fallback.locate(
        window_id="w1", window_key="k", window_hwnd="1", window_pid=1,
        bounds=(100, 100, 240, 120), structured_entities=[], authorized=True,
    )
    icons = [m for m in session.marks if m.kind == "icon"]
    assert len(icons) == 1 and icons[0].source == "omniparser-icon_detect_v3"
    assert icons[0].bbox == (160, 130, 40, 30)
    assert session.omniparser["available"] is True
    desc = fallback.describe()
    assert desc["icon_detection_gate"] is True
    assert desc["blocked_controls"] == []
    # Without the detector the same capture has no icon-only mark and reports blocked.
    fallback2, _, _ = make_visual()
    s2 = fallback2.locate(
        window_id="w1", window_key="k", window_hwnd="1", window_pid=1,
        bounds=(100, 100, 240, 120), structured_entities=[], authorized=True,
    )
    assert not any(m.kind == "icon" for m in s2.marks)
    assert fallback2.describe()["icon_detection_gate"] is False
    assert fallback2.describe()["blocked_controls"]


def test_visual_fallback_locate_click_verify_and_stale_ttl():
    fallback, ocr, ex = make_visual()
    assert fallback.available() and fallback.can_click()
    with pytest.raises(CaptureDenied):
        fallback.locate(window_id="w1", window_key="k", window_hwnd="1", window_pid=1, bounds=(100, 100, 240, 120))
    session = fallback.locate(
        window_id="w1", window_key="k", window_hwnd="1", window_pid=1, bounds=(100, 100, 240, 120),
        structured_entities=[], authorized=True, now=0.0,
    )
    assert session.revision == 1 and len(session.marks) == 3
    d = session.as_dict()
    assert "image" not in d and "marks" in d and d["coordinate_space"] == "global_physical_px"
    assert d["capture"]["sha256"] and d["capture"]["width"] == 240
    assert d["omniparser_v3"]["available"] is False
    run_mark = next(m for m in session.marks if m.label == "Run")
    pwd_mark = next(m for m in session.marks if m.sensitive)
    assert pwd_mark.label == "[redacted]"
    # Click requires the exact mark/revision, then consumes the capture.
    with pytest.raises(Exception):
        fallback.click(window_id="w1", mark_id="m999", expected_revision=1, window_key="k", window_bounds=(100, 100, 240, 120), now=0.5)
    with pytest.raises(Exception):
        fallback.click(window_id="w1", mark_id=run_mark.mark_id, expected_revision=2, window_key="k", window_bounds=(100, 100, 240, 120), now=0.5)
    out = fallback.click(
        window_id="w1", mark_id=run_mark.mark_id, expected_revision=session.revision,
        window_key="k", window_bounds=(100, 100, 240, 120), now=1.0,
    )
    assert out["ok"] and out["point"] == [160, 150]
    assert ex.clicks == [{"point": (160, 150), "hwnd": "1", "pid": 1, "bounds": (100, 100, 240, 120)}]
    assert fallback.latest_session("w1") is None
    # Read-back verification via fresh capture + OCR.
    ver = fallback.verify_text(window_bounds=(100, 100, 240, 120), expected_text="done", authorized=True, settle_s=0)
    assert ver["status"] == "satisfied" and ver["source"] == "visual_ocr" and ver["matched_text"] == "Done"
    with pytest.raises(CaptureDenied):
        fallback.verify_text(window_bounds=(100, 100, 240, 120), expected_text="Done")
    # TTL expiry invalidates a capture.
    clock = {"t": 0.0}
    fb2, _, _ = make_visual(ttl_s=1.0, clock=lambda: clock["t"])
    s2 = fb2.locate(window_id="w1", window_key="k", window_hwnd="1", window_pid=1,
                    bounds=(100, 100, 240, 120), authorized=True, now=0.0)
    with pytest.raises(Exception):
        fb2.validate_target(window_id="w1", mark_id="m1", expected_revision=s2.revision, now=2.0)


# ------------------------------------------------------------------ gateway

class OneWindowDriver:
    generation = "visual-test-window"
    capabilities = DriverCapabilities(
        structured=True, background=False, verification="readback",
        screenshots=False, launch=False, backend="visual-test",
    )

    def __init__(self, bounds=(100, 100, 240, 120)):
        self.bounds = tuple(bounds)
        self.key = WindowKey(platform="win32", desktop_session="1", pid=4321,
                             process_start="ps-1", native_window_id="777", lifecycle=1)
        self.seq = 0
        self.invoked = []

    async def start(self):
        pass

    async def close(self):
        pass

    async def list_windows(self, scope=None):
        return [WindowInfo(key=self.key, title="Canvas App", app_name="CanvasTest",
                           bounds=self.bounds, is_on_screen=True, z_index=10)]

    async def observe_window(self, window, *, query=None, max_elements=None, since=None, session=None):
        self.seq += 1
        return WindowObservation(
            handle=SnapshotHandle(backend="test", driver_generation=self.generation,
                                  window=window, snapshot_id=f"s{self.seq}", tree_revision=self.seq),
            sampled_monotonic_ns=time.monotonic_ns(),
            completeness=COMPLETE,
            elements=[],
            source="test",
            window_title="Canvas App",
            app_name="CanvasTest",
            bounds=self.bounds,
        )

    async def invoke(self, *args, **kwargs):
        self.invoked.append((args, kwargs))
        raise AssertionError("structured invoke must not be used for a visual click")

    async def verify(self, *args, **kwargs):
        return {"status": "unknown"}


def _vctx():
    return GatewayTaskContext("t1", 1, origin="s_app", attempt_id="att-v", scope_generation=0)


def test_gateway_visual_locate_act_journal_sensitive_refusal_and_readback():
    async def go():
        prepared, emitted, events = [], [], []

        def prepare(rec):
            prepared.append({**rec, "args": dict(rec["args"]), "visual": dict(rec["visual"])})

        fallback, ocr, ex = make_visual()
        driver = OneWindowDriver()
        gw = ComputerUseGateway(
            driver,
            authorize=lambda task_id, revision: True,
            authorize_write=lambda ctx: True,
            on_prepare=prepare,
            on_action=emitted.append,
            on_presentation=events.append,
            visual=fallback,
            visual_authorized=True,
        )
        await gw.start()
        caps = gw.capabilities["visual_fallback"]
        assert caps["authorized"] is True and caps["available"] is True
        assert caps["omniparser_v3"]["available"] is False

        loc = await gw.visual_locate(_vctx())
        assert loc["status"] == "ok" and loc["capture_revision"] == 1
        assert loc["coordinate_space"] == "global_physical_px"
        assert loc["capture"]["width"] == 240 and loc["capture"]["height"] == 120
        assert "image" not in loc and "marks" in loc and "fused" in loc
        assert loc["structured_count"] == 0 and loc["visual_only_count"] == 3
        wid = loc["window_id"]
        run_mark = next(m for m in loc["marks"] if m["label"] == "Run")
        pwd_mark = next(m for m in loc["marks"] if m["sensitive"])
        assert pwd_mark["label"] == "[redacted]"
        assert not prepared and not ex.clicks

        # Sensitive mark: needs_confirmation, no journal, no click, confirmation card emitted.
        sens = await gw.visual_act(_vctx(), window_id=wid, mark_id=pwd_mark["mark_id"],
                                   expected_capture_revision=loc["capture_revision"])
        assert sens["status"] == "needs_confirmation" and sens["next"] == "ask_user"
        assert not prepared and not ex.clicks
        assert any(e["kind"] == "needs_confirmation" for e in events)

        # Normal mark with OCR read-back verification.
        out = await gw.visual_act(
            _vctx(), window_id=wid, mark_id=run_mark["mark_id"],
            expected_capture_revision=loc["capture_revision"],
            verify={"text_contains": "Done"},
        )
        assert out["status"] == "verified" and out["effect"] == "confirmed", out
        assert out["verification"]["source"] == "visual_ocr"
        assert out["verification"]["matched_text"] == "Done"
        assert out["visual"]["coordinate_space"] == "global_physical_px"
        assert out["visual"]["mark_id"] == run_mark["mark_id"]
        assert out["click"]["point"] == [160, 150]
        assert ex.clicks[0]["point"] == (160, 150)
        assert not driver.invoked  # structured driver never clicked
        # Journal metadata: shapes/coords/confidence only, no raw text/labels/pixels.
        assert len(prepared) == 1 and prepared[0]["action"] == "visual_click"
        rec = prepared[0]
        assert rec["visual"]["coordinate_space"] == "global_physical_px"
        assert rec["visual"]["bbox"] == {"x": 130, "y": 140, "w": 60, "h": 20}
        assert rec["visual"]["confidence"] == 0.95
        assert "label" not in rec["visual"] and "image" not in str(rec)
        assert "Run" not in str(rec["args"]) and "Done" not in str(rec)
        assert emitted[-1]["status"] == "verified"
        acts = [e for e in events if e["kind"].startswith("action.")]
        assert [e["kind"] for e in acts] == ["action.started", "action.result"]
        assert all(e["attempt_id"] == "att-v" for e in acts)

        # Capture was consumed: reusing the same revision is stale.
        stale = await gw.visual_act(_vctx(), window_id=wid, mark_id=run_mark["mark_id"],
                                    expected_capture_revision=loc["capture_revision"])
        assert stale["status"] == "stale" and stale["error_kind"] == "stale"
        assert len(ex.clicks) == 1

        # Without verification the result is never reported as success.
        loc2 = await gw.visual_locate(_vctx())
        run2 = next(m for m in loc2["marks"] if m["label"] == "Run")
        unv = await gw.visual_act(_vctx(), window_id=wid, mark_id=run2["mark_id"],
                                  expected_capture_revision=loc2["capture_revision"])
        assert unv["status"] == "executed_unverified" and unv["effect"] == "unconfirmed"

    run(go())


def test_gateway_visual_type_journal_sensitive_and_readback():
    async def go():
        prepared, emitted, events = [], [], []

        def prepare(rec):
            prepared.append({**rec, "args": dict(rec["args"]), "visual": dict(rec["visual"])})

        fallback, ocr, ex = make_visual()
        gw = ComputerUseGateway(
            OneWindowDriver(),
            authorize=lambda task_id, revision: True,
            authorize_write=lambda ctx: True,
            on_prepare=prepare,
            on_action=emitted.append,
            on_presentation=events.append,
            visual=fallback,
            visual_authorized=True,
        )
        await gw.start()
        loc = await gw.visual_locate(_vctx())
        wid = loc["window_id"]
        run_mark = next(m for m in loc["marks"] if m["label"] == "Run")
        pwd_mark = next(m for m in loc["marks"] if m["sensitive"])

        # Sensitive target is refused pending confirmation (no click/type/journal).
        sens = await gw.visual_type(
            _vctx(), window_id=wid, mark_id=pwd_mark["mark_id"],
            expected_capture_revision=loc["capture_revision"], text="secret",
        )
        assert sens["status"] == "needs_confirmation" and sens["next"] == "ask_user"
        assert not prepared and not ex.clicks and not ex.typed

        # Invalid text is refused before any capture/click.
        for bad in ("", "x" * 201, "line1\nline2", "tab\there"):
            with pytest.raises(Exception):
                await gw.visual_type(
                    _vctx(), window_id=wid, mark_id=run_mark["mark_id"],
                    expected_capture_revision=loc["capture_revision"], text=bad,
                )
        assert not ex.typed

        # Normal mark: click to focus, Unicode typing, OCR read-back; journal stores length only.
        out = await gw.visual_type(
            _vctx(), window_id=wid, mark_id=run_mark["mark_id"],
            expected_capture_revision=loc["capture_revision"], text="hello 你好",
            verify={"text_contains": "hello"},
        )
        assert out["status"] == "verified" and out["effect"] == "confirmed", out
        assert out["verification"]["source"] == "visual_ocr"
        assert out["verification"]["matched_text"] == "Typed: hello 你好"
        assert out["input"]["typed_length"] == 8 and out["input"]["backend"] == "fake-keyboard"
        assert ex.clicks and ex.clicks[0]["point"] == (160, 150)
        assert ex.typed == [{"text": "hello 你好", "hwnd": "777", "pid": 4321,
                             "bounds": (100, 100, 240, 120)}]
        assert len(prepared) == 1 and prepared[0]["action"] == "visual_type"
        rec = prepared[0]
        assert rec["args"] == {"action": "visual_type", "mark_id": run_mark["mark_id"],
                               "label_length": 3, "text_length": 8}
        assert rec["visual"]["coordinate_space"] == "global_physical_px"
        assert rec["visual"]["text_length"] == 8
        assert "hello" not in str(rec) and "你好" not in str(rec) and "image" not in str(rec)
        assert emitted[-1]["status"] == "verified"
        acts = [e for e in events if e["kind"].startswith("action.")]
        assert [e["kind"] for e in acts] == ["action.started", "action.result"]
        assert all(e["attempt_id"] == "att-v" for e in acts)
        # The capture is consumed; replaying the revision is stale.
        stale = await gw.visual_type(
            _vctx(), window_id=wid, mark_id=run_mark["mark_id"],
            expected_capture_revision=loc["capture_revision"], text="again",
        )
        assert stale["status"] == "stale" and len(ex.typed) == 1

    run(go())


def test_gateway_visual_default_off_and_dispatch_fence():
    async def go():
        # Default: not authorized -> refused before any capture.
        fallback, _, ex = make_visual()
        gw0 = ComputerUseGateway(
            OneWindowDriver(), authorize=lambda t, r: True, authorize_write=lambda c: True,
            visual=fallback, visual_authorized=False,
        )
        await gw0.start()
        loc = await gw0.visual_locate(_vctx())
        assert loc["status"] == "refused" and loc["error_kind"] == "policy_refused"
        assert gw0.capabilities["visual_fallback"]["authorized"] is False
        assert fallback.latest_session("win_001") is None

        # Dispatch fence: authorization revoked during journal/presentation -> no click.
        allowed = {"write": True}
        prepared, emitted = [], []
        fallback, _, ex2 = make_visual()
        gw = ComputerUseGateway(
            OneWindowDriver(),
            authorize=lambda t, r: True,
            authorize_write=lambda c: allowed["write"],
            on_prepare=lambda rec: (prepared.append(rec), allowed.update(write=False)),
            on_action=emitted.append,
            visual=fallback, visual_authorized=True,
        )
        await gw.start()
        loc = await gw.visual_locate(_vctx())
        run_mark = next(m for m in loc["marks"] if m["label"] == "Run")
        before = gw._dispatch_fence_refusals
        out = await gw.visual_act(_vctx(), window_id=loc["window_id"], mark_id=run_mark["mark_id"],
                                  expected_capture_revision=loc["capture_revision"])
        assert out["status"] == "refused" and gw._dispatch_fence_refusals == before + 1
        assert len(prepared) == 1 and not ex2.clicks
        assert emitted[-1]["status"] == "refused"

    run(go())
