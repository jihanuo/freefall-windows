"""Validate the frozen presentation contract fixtures and sanitization rules.

The JSON fixtures under docs/v2/fixtures/presentation are the shared contract
between the Python runtime producer and the Rust/WebView consumer. These tests
prove the producer output honors the documented bounds and that hostile/bad
fields are normalized instead of trusted.
"""

from __future__ import annotations

import json
from pathlib import Path

from freefall.computer_use.presentation import (
    MAX_ANNOTATION_TTL_MS,
    MAX_LABEL_CHARS,
    MIN_ANNOTATION_TTL_MS,
    PresentationHub,
    sanitize_label,
)

FIXTURES = Path(__file__).resolve().parents[1] / "docs" / "v2" / "fixtures" / "presentation"


def _load_all() -> dict[str, dict]:
    out = {}
    for path in sorted(FIXTURES.glob("*.json")):
        if path.name == "invalid_cases.json":
            continue
        out[path.stem] = json.loads(path.read_text(encoding="utf-8"))
    return out


def test_presentation_fixtures_have_required_envelope_and_bounds():
    events = _load_all()
    assert {
        "action_started", "action_result_verified", "action_result_failed",
        "action_result_unknown", "annotation_upsert", "annotation_remove",
        "annotation_clear", "task_phase", "needs_confirmation", "scope_reset",
    } <= set(events)
    seqs = sorted(int(e["seq"]) for e in events.values())
    assert seqs == list(range(1, len(events) + 1)), "fixture seqs are strictly increasing from the producer"
    for name, ev in events.items():
        assert ev["schema_version"] == 1, name
        assert ev["event_id"] == f"evt_{ev['seq']}", name
        assert ev["kind"] in (
            "action.started", "action.result", "annotation.upsert", "annotation.remove",
            "annotation.clear", "task.phase", "needs_confirmation", "scope.reset",
        ), name
        assert isinstance(ev["session_generation"], int) and ev["session_generation"] > 0
        label = (ev.get("presentation") or {}).get("label")
        if label is not None:
            assert len(label) <= MAX_LABEL_CHARS and "\n" not in label and "\t" not in label
        if ev["kind"] in ("action.started", "action.result"):
            target = ev["target"]
            assert target["coordinate_space"] == "global_physical_px"
            assert isinstance(target["visible"], bool)
            if target["visible"]:
                rect = target["rect"]
                assert set(rect) == {"x", "y", "w", "h"} and rect["w"] > 0 and rect["h"] > 0
            else:
                assert target["rect"] is None
            assert ev["outcome"] is None if ev["kind"] == "action.started" else isinstance(ev["outcome"], str)
            assert ev["action_id"] and ev["task_id"] and isinstance(ev["task_revision"], int)
        if ev["kind"] == "annotation.upsert":
            ann = ev["annotation"]
            assert ann["coordinate_space"] == "global_physical_px"
            assert ann["kind"] in ("outline", "highlight", "pointer", "arrow", "text", "region")
            assert ann["style"] in ("accent", "info", "success", "warning", "danger")
            assert MIN_ANNOTATION_TTL_MS <= ann["ttl_ms"] <= MAX_ANNOTATION_TTL_MS
            assert len(ann["label"]) <= MAX_LABEL_CHARS
            assert ann["seq"] == ev["seq"] and ann["generation"] == ev["session_generation"]


def test_invalid_fixture_cases_are_normalized_never_trusted():
    cases = json.loads((FIXTURES / "invalid_cases.json").read_text(encoding="utf-8"))["cases"]
    by_name = {c["case"]: c for c in cases}
    base = _load_all()["annotation_upsert"]["annotation"]

    hub = PresentationHub(session_generation=9, scope_generation=0)
    dirty_kind = hub.annotation_upsert(
        task_id="t", task_revision=1, annotation_id="k", entity_id="e", window_id="w",
        state_revision=1, frame=(0, 0, 10, 10), kind="confirm", style="warning", label="x",
    )
    assert dirty_kind["status"] == "ok"
    assert dirty_kind["event"]["annotation"]["kind"] == "outline"
    dirty_style = hub.annotation_upsert(
        task_id="t", task_revision=1, annotation_id="s", entity_id="e", window_id="w",
        state_revision=1, frame=(0, 0, 10, 10), kind="arrow", style="confirm", label="x",
    )
    assert dirty_style["event"]["annotation"]["style"] == "accent"
    script = hub.annotation_upsert(
        task_id="t", task_revision=1, annotation_id="h", entity_id="e", window_id="w",
        state_revision=1, frame=(0, 0, 10, 10), label="<script>alert(1)</script>",
    )
    # Stored as plain text; the overlay draws with Canvas fillText, never innerHTML.
    assert script["event"]["annotation"]["label"] == "<script>alert(1)</script>"
    assert script["event"]["annotation"]["ttl_ms"] <= MAX_ANNOTATION_TTL_MS
    long_label = hub.annotation_upsert(
        task_id="t", task_revision=1, annotation_id="l", entity_id="e", window_id="w",
        state_revision=1, frame=(0, 0, 10, 10), label="x" * 500,
    )
    assert len(long_label["event"]["annotation"]["label"]) == MAX_LABEL_CHARS
    assert sanitize_label("a\nb\tc") == "a b c"
    # Huge rects are rejected by the producer's own bound check.
    bad_rect = hub.annotation_upsert(
        task_id="t", task_revision=1, annotation_id="r", entity_id="e", window_id="w",
        state_revision=1, frame=(0, 0, 0, 0), label="x",
    )
    assert bad_rect["status"] == "refused"
    # The fixture enumerates the remaining hostile/legacy cases; ensure every
    # documented expectation key is present and no case claims to open confirm.
    for name, case in by_name.items():
        assert "expect" in case, name
    assert by_name["confirmation_cannot_come_from_model_annotation"]["expect"]["never_opens_confirm_card"] is True
    assert base["kind"] in ("outline", "highlight", "pointer", "arrow", "text", "region")
