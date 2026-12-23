"""V3 WP3 context resolver tests + annotation response lifecycle + final
dispatch fence (mock driver; no real desktop or model)."""

from __future__ import annotations

import asyncio

import pytest

from freefall.computer_use.context import (
    ContextProjection,
    Observation,
    project_bounds,
)
from freefall.computer_use.presentation import PresentationHub
from test_computer_use_v2 import FakeDriver, ctx, gateway, run


def _obs(eid, *, source, bounds=(10, 10, 100, 30), window="win_001", rev=1, at=1000.0,
         names=(), space="global_physical_px", visible=True, invalidated=False, ttl=4000,
         doc="book1", nav="", app="Excel"):
    return Observation(
        entity_id=eid, window_id=window, source=source, revision=rev, observed_at_ms=at,
        valid_until_ms=at + ttl, bounds=dict(zip("xywh", bounds)), coordinate_space=space,
        app=app, document_id=doc, navigation_id=nav, semantic_names=tuple(names),
        visible=visible, invalidated=invalidated,
    )


def test_selection_beats_pointer_hover_for_deictic_reference():
    proj = ContextProjection()
    proj.update(_obs("excel:book1:B5", source="selection", names=("B5", "Total", "公式")))
    proj.update(_obs("excel:book1:C7", source="pointer", names=("C7", "Other")))
    proj.update(_obs("excel:book1:B5", source="focus"))
    anchor = proj.capture_anchor(now_ms=2000.0, window_id="win_001")
    r = proj.resolve("这个公式", now_ms=2100.0, anchor=anchor)
    assert r.status == "resolved" and r.chosen["entity_id"] == "excel:book1:B5"
    assert r.chosen["source"] == "selection"
    # The pointer alone is still a valid fallback when no selection exists.
    proj2 = ContextProjection()
    proj2.update(_obs("excel:book1:C7", source="pointer", names=("C7",)))
    a2 = proj2.capture_anchor(now_ms=2000.0, window_id="win_001")
    r2 = proj2.resolve("这个", now_ms=2100.0, anchor=a2)
    assert r2.status == "resolved" and r2.chosen["entity_id"] == "excel:book1:C7"


def test_recent_annotation_wins_and_old_annotation_cleared_from_context():
    proj = ContextProjection()
    proj.update(_obs("excel:book1:B5", source="selection", names=("B5",)))
    proj.update(_obs("excel:book1:D4", source="pointer", names=("D4",)))
    anns = [{"annotation_id": "a1", "entity_id": "excel:book1:B5", "seq": 4}]
    r = proj.resolve("刚才标出的那个", now_ms=2100.0, annotations=anns, active_window="win_001")
    assert r.status == "resolved" and r.chosen["entity_id"] == "excel:book1:B5"
    # Annotation target invalidated: never resolved by old bounds.
    proj.remove("excel:book1:B5", "annotation target closed")
    r2 = proj.resolve("刚才标出的那个", now_ms=2200.0, annotations=anns, active_window="win_001")
    assert r2.status == "stale" and r2.chosen is None


def test_conflicting_names_clarify_and_never_guess():
    proj = ContextProjection()
    proj.update(_obs("excel:book1:E2", source="explicit", names=("Total",)))
    proj.update(_obs("excel:book1:E9", source="explicit", names=("Total",)))
    r = proj.resolve("Total", now_ms=2000.0, active_window="win_001")
    assert r.status == "clarify" and r.chosen is None
    assert {c["entity_id"] for c in r.candidates} == {"excel:book1:E2", "excel:book1:E9"}


def test_stale_expired_and_invalidated_entities_require_observation():
    proj = ContextProjection(ttl_ms=1000)
    proj.update(_obs("excel:book1:B5", source="selection", at=1000.0, ttl=1000, names=("B5",)))
    r = proj.resolve("B5", now_ms=3000.0, active_window="win_001")
    assert r.status == "stale" and r.chosen is None
    proj.update(_obs("excel:book1:B5", source="selection", at=3000.0, ttl=5000, names=("B5",)))
    assert proj.resolve("B5", now_ms=3100.0, active_window="win_001").status == "resolved"
    removed = proj.invalidate_window("win_001", "window destroyed")
    assert removed == ["excel:book1:B5"]
    assert proj.resolve("B5", now_ms=3200.0, active_window="win_001").status in ("stale", "reobserve")


def test_document_switch_navigation_and_window_change_invalidate_old_entities():
    proj = ContextProjection()
    proj.update(_obs("browser:tab1:btn", source="focus", window="win_002", doc="tab1", nav="nav-1"))
    proj.update(_obs("excel:book1:B5", source="selection", window="win_001", doc="book1"))
    assert proj.invalidate_window("win_001") == ["excel:book1:B5"]
    assert proj.note_navigation("win_002", "nav-2") == ["browser:tab1:btn"]
    # A selection from another window is stale for the active window.
    proj.update(_obs("excel:book2:B5", source="selection", window="win_003", doc="book2", names=("B5",)))
    r = proj.resolve("B5", now_ms=4000.0, active_window="win_002")
    assert r.status == "stale" and r.chosen is None
    # Revision change forces re-observation instead of acting on old coordinates.
    proj.update(_obs("excel:book3:B5", source="selection", window="win_002", doc="book3", rev=2, at=4000.0))
    r2 = proj.resolve("excel:book3:B5", now_ms=4100.0, active_window="win_002", current_revisions={"excel:book3:B5": 3})
    assert r2.status == "reobserve" and r2.chosen is None


def test_hidden_target_is_not_resolved_and_coordinate_spaces_never_mix():
    proj = ContextProjection()
    proj.update(_obs("excel:book1:B5", source="selection", window="win_001", visible=False))
    proj.update(_obs("excel:book1:C7", source="focus", window="win_001", names=("C7",)))
    anchor = proj.capture_anchor(now_ms=2000.0, window_id="win_001")
    r = proj.resolve("这个", now_ms=2100.0, anchor=anchor)
    # Hidden selection is not offered; focus fallback is explicitly labelled.
    assert r.chosen is None or r.chosen["entity_id"] != "excel:book1:B5"
    b = {"x": 1, "y": 2, "w": 10, "h": 8}
    assert project_bounds(b, "global_physical_px", "global_physical_px") == b
    with pytest.raises(ValueError):
        project_bounds(b, "document_logical", "global_physical_px")
    assert project_bounds(b, "document_logical", "global_physical_px", lambda bb, s, t: {**bb, "x": bb["x"] * 2})["x"] == 2
    with pytest.raises(ValueError):
        proj.update(Observation(entity_id="x", window_id="w", coordinate_space="made_up"))


def test_annotation_response_id_invalidation_clears_only_old_answer():
    hub = PresentationHub(session_generation=7)
    out1 = hub.annotation_upsert(task_id="t1", task_revision=1, annotation_id="a1", entity_id="e1",
                                 window_id="win_001", state_revision=2, frame=(10, 10, 50, 20),
                                 label="old answer", response_id="resp_old")
    out2 = hub.annotation_upsert(task_id="t1", task_revision=1, annotation_id="a2", entity_id="e2",
                                 window_id="win_001", state_revision=2, frame=(20, 20, 50, 20),
                                 label="new answer", response_id="resp_new")
    assert out1["status"] == "ok" and out2["status"] == "ok"
    assert len(hub.active_annotations()) == 2
    removed = hub.invalidate_response("resp_old")
    assert [e["annotation_id"] for e in removed] == ["a1"]
    remaining = hub.active_annotations()
    assert [a["annotation_id"] for a in remaining] == ["a2"]
    assert remaining[0]["response_id"] == "resp_new"


def test_gateway_final_dispatch_fence_blocks_cancel_during_presentation_await():
    events = []

    async def on_presentation(ev):
        events.append(ev.get("kind"))
        if ev.get("kind") == "action.started":
            # Simulate cancellation/revocation landing during the await just
            # before dispatch (e.g. pause/stop while presenting progress).
            allowed["write"] = False
            await asyncio.sleep(0)

    allowed = {"write": True}

    class RecordingDriver(FakeDriver):
        async def invoke(self, window, target, action, args, *, preconditions=None, session=None):
            self.calls.append(("invoke", action))
            return await super().invoke(window, target, action, args, preconditions=preconditions, session=session)

    async def go():
        gw, driver = gateway(
            RecordingDriver(),
            authorize_write=lambda c: allowed["write"],
            on_presentation=on_presentation,
            on_action=lambda record: events.append(("record", record.get("status"))),
        )
        p = await gw.observe(ctx(), window_id="win_001")
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        r = await gw.act(ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "x"},
                         expected_state_revision=p["task_view"]["state_revision"],
                         verify={"field": "value", "equals": "x"})
        assert r["status"] == "refused"
        assert gw._dispatch_fence_checks >= 1 and gw._dispatch_fence_refusals >= 1
        assert not any(c[0] == "invoke" for c in driver.calls)
        # Gateway never claims the value changed when dispatch was fenced.
        assert ("record", "refused") in events

    run(go())
