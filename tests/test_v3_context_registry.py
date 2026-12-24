"""V3 WP3 registry bridge tests: DesktopRegistry window/entity observations are
projected into ContextProjection without a second world model, preserving
selection/pointer/focus sources, revision/bounds and secure-element exclusion."""

from __future__ import annotations

import asyncio

from freefall.computer_use.contracts import FRESH
from freefall.computer_use.context import ContextProjection
from freefall.computer_use.environment import DesktopRegistry
from test_computer_use_v2 import FakeDriver, ctx, run


def _registry():
    driver = FakeDriver()
    reg = DesktopRegistry(driver_generation=driver.generation)
    info = driver._windows[0]
    wid = reg.upsert_window(info)
    obs = run(driver.observe_window(driver.key))
    reg.observe(wid, obs)
    entities = reg.window(wid).entities
    by_name = {str(e.name or ""): e.entity_id for e in entities.values()}
    return driver, reg, wid, by_name


def test_registry_projection_selection_beats_pointer_and_resolves_semantics():
    driver, reg, wid, by_name = _registry()
    doc = by_name.get("Document") or next(iter(by_name.values()))
    save = by_name.get("Save") or next(e for n, e in by_name.items() if "save" in n.lower())
    proj = ContextProjection()
    n = proj.sync_registry(reg, active_window=wid, selection_entity_id=doc, pointer_entity_id=save,
                           focus_entity_id=save, now_ms=1000.0)
    assert n >= 2
    anchor = proj.capture_anchor(now_ms=1100.0, window_id=wid)
    r = proj.resolve("这个", now_ms=1200.0, anchor=anchor)
    assert r.status == "resolved" and r.chosen["entity_id"] == doc
    assert r.chosen["source"] == "selection"
    assert r.chosen["coordinate_space"] == "global_physical_px"
    # Semantic name resolution works from projected entities.
    rs = proj.resolve("Save", now_ms=1200.0, active_window=wid)
    assert rs.status == "resolved" and rs.chosen["entity_id"] == save
    # Changing the selection replaces the old selection source (no stale candidate).
    proj.sync_registry(reg, active_window=wid, selection_entity_id=save, now_ms=1300.0)
    anchor2 = proj.capture_anchor(now_ms=1350.0, window_id=wid)
    r2 = proj.resolve("这个", now_ms=1400.0, anchor=anchor2)
    assert r2.status == "resolved" and r2.chosen["entity_id"] == save


def test_registry_projection_updates_bounds_revision_and_handles_annotation():
    driver, reg, wid, by_name = _registry()
    eid = next(iter(by_name.values()))
    proj = ContextProjection()
    proj.sync_registry(reg, active_window=wid, selection_entity_id=eid, now_ms=1000.0)
    state = reg.window(wid)
    rev1 = state.state_revision
    # Simulate an updated entity frame from a newer observation.
    for rec in state.entities.values():
        if rec.entity_id == eid:
            rec.frame = (50, 60, 90, 30)
    state.state_revision = rev1 + 3
    proj.sync_registry(reg, active_window=wid, selection_entity_id=eid, now_ms=2000.0)
    anchor = proj.capture_anchor(now_ms=2100.0, window_id=wid)
    r = proj.resolve("这个", now_ms=2200.0, anchor=anchor)
    assert r.status == "resolved" and r.chosen["bounds"] == {"x": 50, "y": 60, "w": 90, "h": 30}
    assert r.chosen["revision"] == rev1 + 3
    # A recent annotation source is projected with its annotation rect.
    ann = {"entity_id": eid, "window_id": wid, "rect": {"x": 55, "y": 61, "w": 88, "h": 28},
           "state_revision": rev1 + 3, "coordinate_space": "global_physical_px", "visible": True, "seq": 7}
    proj.sync_registry(reg, active_window=wid, annotations=[ann], now_ms=2300.0)
    ra = proj.resolve("刚才标出的那个", now_ms=2400.0, annotations=[ann], active_window=wid)
    assert ra.status == "resolved" and ra.chosen["bounds"]["x"] == 55
    assert ra.chosen["source"] == "recent_annotation"


def test_registry_projection_excludes_secure_entities_and_drops_closed_windows():
    driver, reg, wid, by_name = _registry()
    wid2 = reg.upsert_window(driver._windows[0])
    # Add a password-like entity on a second observation.
    driver.elements.append({
        "row": len(driver.elements), "role": "Edit", "name": "Password",
        "automation_id": "PasswordBox", "enabled": True, "actions": ["set_value", "type_text"],
        "frame": (10, 10, 100, 30), "parent_row": None, "value": "secret-should-not-project", "secure": True,
    })
    obs = run(driver.observe_window(driver.key))
    reg.observe(wid2, obs)
    proj = ContextProjection()
    proj.sync_registry(reg, active_window=wid2, now_ms=1000.0)
    names = {n for o in proj.observations(now_ms=1100.0) for n in o.semantic_names}
    assert "Password" not in names and "PasswordBox" not in names
    assert all(o.sensitivity != "secret" for o in proj.observations(now_ms=1100.0))
    # Window no longer fresh -> projections removed and resolution requires re-observe.
    for rec in reg.window(wid2).entities.values():
        pass
    state = reg.window(wid2)
    state.status = "closed"
    proj.sync_registry(reg, active_window=wid2, now_ms=2000.0)
    r = proj.resolve("Save", now_ms=2100.0, active_window=wid2)
    assert r.status in ("stale", "reobserve", "not_found") and r.chosen is None
    assert any("no longer fresh" in i["reason"] for i in proj.invalidations)
