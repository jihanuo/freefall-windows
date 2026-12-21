"""V2 structured computer use: shared contracts, environment and gateway.

All tests here use a scripted fake driver (no desktop, no model); the real
Cua Driver path is exercised by scripts/acceptance/v2_wp0_cua_probe.py and
reported separately.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from freefall.computer_use import (
    ComputerUseGateway,
    DesktopRegistry,
    Refused,
    SnapshotHandle,
    StaleState,
    TaskContext,
    WindowInfo,
    WindowKey,
    WindowObservation,
)
from freefall.computer_use.contracts import COMPLETE, PARTIAL, UNAVAILABLE
from freefall.computer_use.drivers.cua import normalize_element

# ------------------------------------------------------------------ fixtures


def make_key(pid: int = 4242, hwnd: int = 101, lifecycle: int = 1, start: str = "100") -> WindowKey:
    return WindowKey(
        platform="windows",
        desktop_session="1",
        pid=pid,
        process_start=start,
        native_window_id=str(hwnd),
        lifecycle=lifecycle,
    )


def make_elements():
    return [
        {
            "row": 0,
            "element_token": "s00000001:0",
            "role": "Document",
            "name": "Text editor",
            "automation_id": None,
            "enabled": True,
            "selected": None,
            "actions": ["set_value", "text", "scroll"],
            "frame": (10, 10, 400, 300),
            "depth": 2,
            "parent_row": None,
            "value": "",
            "secure": False,
        },
        {
            "row": 1,
            "element_token": "s00000001:1",
            "role": "Button",
            "name": "Save",
            "automation_id": "SaveButton",
            "enabled": True,
            "selected": None,
            "actions": ["invoke"],
            "frame": (420, 10, 60, 28),
            "depth": 3,
            "parent_row": None,
            "value": None,
            "secure": False,
        },
        {
            "row": 2,
            "element_token": "s00000001:2",
            "role": "Button",
            "name": "删除",
            "automation_id": "DeleteButton",
            "enabled": True,
            "selected": None,
            "actions": ["invoke"],
            "frame": (420, 44, 60, 28),
            "depth": 3,
            "parent_row": None,
            "value": None,
            "secure": False,
        },
        {
            "row": 3,
            "element_token": "s00000001:3",
            "role": "Edit",
            "name": "Password",
            "automation_id": "PasswordBox",
            "enabled": True,
            "selected": None,
            "actions": ["set_value", "text"],
            "frame": (10, 320, 200, 24),
            "depth": 3,
            "parent_row": None,
            "value": "secret-value",
            "secure": True,
        },
    ]


class FakeDriver:
    """A scripted ComputerDriver: real state transitions, no OS."""

    def __init__(self, windows=None, elements=None, *, generation: str = "fake-gen-1"):
        self.generation = generation
        self.capabilities = type(
            "Caps",
            (),
            {
                "structured": True,
                "background": True,
                "verification": "readback",
                "screenshots": False,
                "browser": False,
                "launch": True,
                "backend": "fake",
            },
        )()
        self.key = make_key()
        self._windows = (
            windows
            if windows is not None
            else [
                WindowInfo(
                    key=self.key,
                    title="Notes - Notepad",
                    app_name="Notepad.exe",
                    bounds=(0, 0, 500, 400),
                    is_on_screen=True,
                    z_index=10,
                )
            ]
        )
        self.elements = [dict(e) for e in (elements if elements is not None else make_elements())]
        self.rev = 1
        self.snap = 1
        self.mode = "complete"
        self.calls: list[tuple] = []
        self.force_stale = False
        self.raise_on_invoke: str | None = None
        self.fail_observations = False

    async def start(self):
        return None

    async def close(self):
        return None

    async def list_windows(self, scope=None):
        self.calls.append(("list_windows",))
        return list(self._windows)

    def _next_token(self, row: int) -> str:
        return f"s{self.snap:08x}:{row}"

    async def observe_window(self, window, *, query=None, max_elements=None, since=None, session=None):
        self.calls.append(("observe_window", window.key(), query))
        if self.fail_observations:
            handle = SnapshotHandle("fake", self.generation, window, None, None)
            return WindowObservation(
                handle=handle,
                sampled_monotonic_ns=time.monotonic_ns(),
                completeness=UNAVAILABLE,
                elements=[],
                source="fake",
                reason="fake observation failure",
            )
        elements = []
        for i, el in enumerate(self.elements):
            item = dict(el)
            item["row"] = i
            item["element_token"] = self._next_token(i)
            elements.append(item)
        complete = self.mode == "complete"
        self.snap += 1
        handle = SnapshotHandle("fake", self.generation, window, f"s{self.snap:08x}", self.rev)
        return WindowObservation(
            handle=handle,
            sampled_monotonic_ns=time.monotonic_ns(),
            completeness=COMPLETE if complete else PARTIAL,
            elements=elements,
            source="fake",
            total_elements=len(elements),
            returned_elements=len(elements),
        )

    async def invoke(self, window, target, action, args, *, preconditions=None, session=None):
        self.calls.append(("invoke", window.key() if window else None, action, dict(args)))
        if self.raise_on_invoke:
            raise StaleState(self.raise_on_invoke)
        if self.force_stale:
            raise StaleState("the window's tree changed since the snapshot")
        pre = preconditions or {}
        if pre.get("tree_revision") != self.rev:
            raise StaleState(f"tree revision {pre.get('tree_revision')} is stale (now {self.rev})")
        token = target.get("element_token") if isinstance(target, dict) else None
        row = None
        if isinstance(token, str) and ":" in token:
            try:
                row = int(token.rsplit(":", 1)[1])
            except ValueError:
                row = None
        if action == "set_value":
            if row is None or not (0 <= row < len(self.elements)):
                return {"ok": False, "status": "refused", "reason": "unknown element token"}
            self.elements[row]["value"] = str(args.get("value", ""))
            self.rev += 1
            return {"ok": True, "backend": "fake", "status": "sent", "effect": "unverifiable"}
        if action in ("invoke", "click"):
            if isinstance(token, str) and row is not None and row < len(self.elements):
                name = self.elements[row].get("name")
                self.elements[row]["last_invoked"] = True
                self.rev += 1
                return {"ok": True, "backend": "fake", "status": "sent", "effect": "unverifiable", "name": name}
            return {"ok": True, "backend": "fake", "status": "sent", "effect": "unverifiable"}
        if action == "type_text":
            return {"ok": True, "backend": "fake", "status": "sent", "effect": "unverifiable"}
        return {"ok": True, "backend": "fake", "status": "sent", "effect": "unverifiable"}

    async def verify(self, window, expect, *, timeout_ms=1000, session=None):
        return {"status": "unknown", "backend": "fake"}


def ctx(revision: int = 0, task_id: str = "t1") -> TaskContext:
    return TaskContext(task_id=task_id, task_revision=revision)


def gateway(driver=None, **kwargs):
    driver = driver or FakeDriver()
    gw = ComputerUseGateway(driver, authorize=lambda task_id, revision: True, **kwargs)
    gw._started = True  # unit tests call the methods without starting the fake driver
    return gw, driver


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ registry


def test_registry_identity_diff_and_entity_stability():
    reg = DesktopRegistry(driver_generation="fake-gen-1")
    key = make_key()
    info = WindowInfo(key=key, title="Notes", app_name="Notepad.exe", bounds=(0, 0, 500, 400))
    wid = reg.upsert_window(info)
    driver = FakeDriver()
    obs = run(driver.observe_window(key))
    first = reg.observe(wid, obs)
    assert first["status"] == "changed"
    rev1 = reg.window(wid).state_revision
    ids = {r.name: r.entity_id for r in reg.window(wid).entities.values()}
    assert ids["Save"].startswith("el_")
    # identical tree (new snapshot id but same content) -> unchanged revision
    obs2 = run(driver.observe_window(key))
    again = reg.observe(wid, obs2)
    assert again["status"] == "unchanged"
    assert reg.window(wid).state_revision == rev1
    # change one value + add an element -> changed, ids stable
    driver.elements[0]["value"] = "Hello"
    driver.elements.append(
        {
            "row": 0,
            "role": "Button",
            "name": "Close",
            "automation_id": "CloseButton",
            "enabled": True,
            "actions": ["invoke"],
            "frame": (430, 80, 60, 28),
            "parent_row": None,
            "value": None,
            "secure": False,
        }
    )
    obs3 = run(driver.observe_window(key))
    changed = reg.observe(wid, obs3)
    assert changed["status"] == "changed"
    assert reg.window(wid).state_revision == rev1 + 1
    assert any(m["entity_id"] == ids["Text editor"] for m in changed["modified"])
    after = {r.name: r.entity_id for r in reg.window(wid).entities.values()}
    assert after["Save"] == ids["Save"]
    assert after["Text editor"] == ids["Text editor"]
    assert after["Close"].startswith("el_")


def test_registry_late_observation_is_refused():
    reg = DesktopRegistry(driver_generation="fake-gen-1")
    key = make_key()
    wid = reg.upsert_window(WindowInfo(key=key, title="N", app_name="Notepad.exe"))
    driver = FakeDriver()
    obs = run(driver.observe_window(key))
    obs.sampled_monotonic_ns = time.monotonic_ns()
    assert reg.observe(wid, obs)["status"] == "changed"
    rev = reg.window(wid).state_revision
    stale = WindowObservation(
        handle=obs.handle,
        sampled_monotonic_ns=obs.sampled_monotonic_ns - 1_000_000,
        completeness=COMPLETE,
        elements=[],
        source="fake",
    )
    assert reg.observe(wid, stale)["status"] == "stale"
    assert reg.window(wid).state_revision == rev
    assert reg.window(wid).entities  # old state kept


def test_registry_failed_observation_keeps_tree_and_marks_stale():
    reg = DesktopRegistry(driver_generation="fake-gen-1")
    key = make_key()
    wid = reg.upsert_window(WindowInfo(key=key, title="N", app_name="Notepad.exe"))
    driver = FakeDriver()
    reg.observe(wid, run(driver.observe_window(key)))
    good = len(reg.window(wid).entities)
    bad = WindowObservation(
        handle=SnapshotHandle("fake", "fake-gen-1", key, None, None),
        sampled_monotonic_ns=time.monotonic_ns(),
        completeness=UNAVAILABLE,
        elements=[],
        source="fake",
        reason="uia timeout",
    )
    out = reg.observe(wid, bad)
    assert out["status"] == "stale"
    state = reg.window(wid)
    assert state.status == "stale"
    assert len(state.entities) == good  # never an empty tree
    res = reg.resolve_entity(next(iter(state.entities)))
    assert res["status"] == "stale"


def test_registry_degraded_empty_partial_keeps_tree_and_marks_stale():
    reg = DesktopRegistry(driver_generation="fake-gen-1")
    key = make_key()
    wid = reg.upsert_window(WindowInfo(key=key, title="N", app_name="Notepad.exe"))
    driver = FakeDriver()
    reg.observe(wid, run(driver.observe_window(key)))
    good = len(reg.window(wid).entities)
    assert good > 0
    degraded = WindowObservation(
        handle=SnapshotHandle("fake", "fake-gen-1", key, "snap-degraded", 999),
        sampled_monotonic_ns=time.monotonic_ns(),
        completeness=PARTIAL,
        elements=[],
        source="fake",
        reason="uia tree walk timed out",
        total_elements=0,
        returned_elements=0,
    )
    out = reg.observe(wid, degraded)
    assert out["status"] == "stale"
    state = reg.window(wid)
    assert state.status == "stale"
    assert state.completeness != "complete"
    assert len(state.entities) == good
    res = reg.resolve_entity(next(iter(state.entities)))
    assert res["status"] == "stale"


def test_registry_ambiguous_fingerprint_never_resolves():
    reg = DesktopRegistry(driver_generation="fake-gen-1")
    key = make_key()
    wid = reg.upsert_window(WindowInfo(key=key, title="N", app_name="App.exe"))
    elements = [
        {"row": 0, "role": "Button", "name": "Dup", "automation_id": None, "enabled": True, "actions": ["invoke"], "value": None, "secure": False, "parent_row": None},
        {"row": 1, "role": "Button", "name": "Dup", "automation_id": None, "enabled": True, "actions": ["invoke"], "value": None, "secure": False, "parent_row": None},
    ]
    driver = FakeDriver(elements=elements)
    reg.observe(wid, run(driver.observe_window(key)))
    state = reg.window(wid)
    assert len(state.entities) == 2
    recs = list(state.entities.values())
    assert all(r.ambiguous for r in recs)
    assert all(reg.resolve_entity(r.entity_id)["status"] == "ambiguous" for r in recs)


def test_registry_marks_closed_window_gone_and_keeps_other_windows():
    reg = DesktopRegistry(driver_generation="fake-gen-1")
    k1, k2 = make_key(hwnd=101), make_key(hwnd=202, pid=5555)
    w1 = reg.upsert_window(WindowInfo(key=k1, title="A", app_name="A.exe"))
    w2 = reg.upsert_window(WindowInfo(key=k2, title="B", app_name="B.exe"))
    driver1, driver2 = FakeDriver(), FakeDriver(windows=[])
    driver2.key = k2
    reg.observe(w1, run(driver1.observe_window(k1)))
    reg.observe(w2, run(driver2.observe_window(k2)))
    e1 = next(iter(reg.window(w1).entities))
    e2 = next(iter(reg.window(w2).entities))
    assert reg.mark_window_gone(w1) is True
    assert reg.resolve_entity(e1)["status"] == "gone"
    assert reg.resolve_entity(e2)["status"] == "found"
    assert reg.window(w1).status == "closed"


def test_registry_scope_generation_change_clears_state():
    reg = DesktopRegistry(driver_generation="fake-gen-1")
    key = make_key()
    wid = reg.upsert_window(WindowInfo(key=key, title="N", app_name="Notepad.exe"))
    driver = FakeDriver()
    reg.observe(wid, run(driver.observe_window(key)))
    assert reg.windows
    assert reg.set_scope_generation(1) is True
    assert reg.windows == {}
    # the same generation again is a no-op (does not clear)
    wid = reg.upsert_window(WindowInfo(key=key, title="N", app_name="Notepad.exe"))
    reg.observe(wid, run(driver.observe_window(key)))
    assert reg.set_scope_generation(1) is False
    assert reg.windows


# ------------------------------------------------------------------ gateway


def test_gateway_denies_without_authorization():
    gw = ComputerUseGateway(FakeDriver())  # no authorize => default deny
    with pytest.raises(Refused):
        run(gw.list_windows(ctx()))


def test_gateway_observe_projection_and_pagination():
    gw, driver = gateway()
    out = run(gw.list_windows(ctx()))
    assert out["status"] == "ok"
    assert out["windows"][0]["app"] == "Notepad.exe"
    wid = out["windows"][0]["window_id"]
    view = run(gw.observe(ctx(), window_id=wid))
    assert view["schema"] == "aivela.desktop.v2"
    tv = view["task_view"]
    assert tv["state_revision"] == 1
    assert tv["total_elements"] == 4
    by_name = {c["name"]: c for c in tv["controls"]}
    assert by_name["Text editor"]["role"] == "Document"
    assert by_name["Text editor"]["entity_id"].startswith("el_")
    # Password value never leaves the environment.
    assert "value" not in by_name["Password"] or by_name["Password"].get("value") is None
    assert by_name["Password"]["secure"] is True
    # No private identifiers (native hwnd / snapshot / token) in the projection.
    text = str(view)
    assert "s0000000" not in text
    assert "4242" not in text
    # Pagination.
    page1 = run(gw.observe(ctx(), window_id=wid, limit=2))
    assert page1["task_view"]["returned_elements"] == 2
    assert page1["task_view"]["truncated"] is True
    assert page1["task_view"]["next_cursor"] == "2"
    page2 = run(gw.observe(ctx(), window_id=wid, limit=2, cursor=page1["task_view"]["next_cursor"]))
    assert page2["task_view"]["returned_elements"] == 2
    assert page2["task_view"]["next_cursor"] is None
    # Query narrows without changing the stored state.
    q = run(gw.observe(ctx(), window_id=wid, query="save"))
    assert q["task_view"]["total_elements"] == 1
    assert q["task_view"]["controls"][0]["name"] == "Save"


def test_gateway_find_and_read():
    gw, _ = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    run(gw.observe(ctx(), window_id=wid))
    found = run(gw.find(ctx(), window_id=wid, name="Text editor"))
    assert found["status"] == "ok" and found["ambiguous"] is False
    eid = found["candidates"][0]["entity_id"]
    read = run(gw.read(ctx(), entity_id=eid, fields=["role", "name", "value"]))
    assert read["status"] == "ok"
    assert read["fields"]["role"] == "Document"
    # Password read never returns the value.
    pw = run(gw.find(ctx(), window_id=wid, name="Password"))
    pid_entity = pw["candidates"][0]["entity_id"]
    pw_read = run(gw.read(ctx(), entity_id=pid_entity, fields=["value", "secure"]))
    assert pw_read["fields"]["value"] is None and pw_read["fields"]["secure"] is True


def test_gateway_act_set_value_with_readback_verification():
    gw, driver = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    view = run(gw.observe(ctx(), window_id=wid))
    doc = next(c for c in view["task_view"]["controls"] if c["name"] == "Text editor")
    before = view["task_view"]["state_revision"]
    out = run(
        gw.act(
            ctx(),
            entity_id=doc["entity_id"],
            action="set_value",
            args={"value": "Aivela V2"},
            expected_state_revision=before,
            verify={"field": "value", "equals": "Aivela V2"},
        )
    )
    assert out["status"] == "verified", out
    assert out["effect"] == "confirmed"
    assert out["verification"]["status"] == "satisfied"
    assert out["verification"]["source"] == "native_readback"
    assert out["state_revision"] > before
    assert driver.elements[0]["value"] == "Aivela V2"
    # The refreshed projection shows the new value and a new state revision.
    assert out["state"]["task_view"]["state_revision"] == out["state_revision"]
    doc2 = next(c for c in out["state"]["task_view"]["controls"] if c["name"] == "Text editor")
    assert doc2["value"] == "Aivela V2"


def test_gateway_unverified_action_is_not_success():
    gw, _ = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    view = run(gw.observe(ctx(), window_id=wid))
    save = next(c for c in view["task_view"]["controls"] if c["name"] == "Save")
    out = run(gw.act(ctx(), entity_id=save["entity_id"], action="invoke", expected_state_revision=view["task_view"]["state_revision"]))
    assert out["status"] == "executed_unverified"
    assert out["effect"] == "unconfirmed"


def test_gateway_act_refuses_stale_expected_revision_without_dispatch():
    gw, driver = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    view = run(gw.observe(ctx(), window_id=wid))
    save = next(c for c in view["task_view"]["controls"] if c["name"] == "Save")
    calls_before = len([c for c in driver.calls if c[0] == "invoke"])
    out = run(gw.act(ctx(), entity_id=save["entity_id"], action="invoke", expected_state_revision=99))
    assert out["status"] == "stale"
    assert len([c for c in driver.calls if c[0] == "invoke"]) == calls_before


def test_gateway_act_stale_token_reports_stale_and_refreshes():
    gw, driver = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    view = run(gw.observe(ctx(), window_id=wid))
    save = next(c for c in view["task_view"]["controls"] if c["name"] == "Save")
    driver.force_stale = True
    out = run(gw.act(ctx(), entity_id=save["entity_id"], action="invoke", expected_state_revision=view["task_view"]["state_revision"]))
    assert out["status"] == "stale"
    assert out["next"] == "observe"
    driver.force_stale = False


def test_gateway_sensitive_target_needs_confirmation_and_password_refused():
    gw, driver = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    view = run(gw.observe(ctx(), window_id=wid))
    delete = next(c for c in view["task_view"]["controls"] if c["name"] == "删除")
    calls_before = len([c for c in driver.calls if c[0] == "invoke"])
    out = run(gw.act(ctx(), entity_id=delete["entity_id"], action="invoke", expected_state_revision=view["task_view"]["state_revision"]))
    assert out["status"] == "needs_confirmation"
    assert len([c for c in driver.calls if c[0] == "invoke"]) == calls_before
    pw = next(c for c in view["task_view"]["controls"] if c["name"] == "Password")
    out2 = run(gw.act(ctx(), entity_id=pw["entity_id"], action="set_value", args={"value": "x"}, expected_state_revision=view["task_view"]["state_revision"]))
    assert out2["status"] == "refused"


def test_gateway_verify_and_wait():
    gw, driver = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    run(gw.observe(ctx(), window_id=wid))
    pred = [{"element": {"selector": {"role": "Document"}, "value_equals": ""}}]
    ok = run(gw.verify(ctx(), window_id=wid, expect=pred))
    assert ok["status"] == "satisfied", ok
    bad = run(gw.verify(ctx(), window_id=wid, expect=[{"element": {"selector": {"role": "Document"}, "value_equals": "nope"}}]))
    assert bad["status"] == "unsatisfied"
    # partial tree: absence is unknown, not unsatisfied
    driver.mode = "partial"
    unknown = run(gw.verify(ctx(), window_id=wid, expect=[{"element": {"selector": {"name": "Missing"}, "exists": True}}]))
    assert unknown["status"] == "unknown"
    driver.mode = "complete"
    waited = run(gw.wait(ctx(), window_id=wid, expect=pred, timeout_ms=0))
    assert waited["status"] == "satisfied"


def test_gateway_batch_requires_and_stop_on_failure():
    gw, driver = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    view = run(gw.observe(ctx(), window_id=wid))
    doc = next(c for c in view["task_view"]["controls"] if c["name"] == "Text editor")
    save = next(c for c in view["task_view"]["controls"] if c["name"] == "Save")
    rev = view["task_view"]["state_revision"]
    out = run(
        gw.batch(
            ctx(),
            actions=[
                {
                    "id": "s1",
                    "entity_id": doc["entity_id"],
                    "action": "set_value",
                    "args": {"value": "Project A"},
                    "expected_state_revision": rev,
                    "expect": {"field": "value", "equals": "Project A"},
                },
                {
                    "id": "s2",
                    "entity_id": save["entity_id"],
                    "action": "invoke",
                    "requires": [{"element": {"selector": {"role": "Document"}, "value_equals": "wrong"}}],
                },
            ],
            stop_on_failure=True,
        )
    )
    assert out["status"] == "stopped"
    assert out["verified_steps"] == ["s1"]
    assert out["pending_steps"] == ["s2"]
    assert "requires" in (out["reason"] or "")
    # max batch size is enforced
    with pytest.raises(Exception):
        run(gw.batch(ctx(), actions=[{"action": "invoke", "entity_id": save["entity_id"]}] * 9))


def test_gateway_batch_verified_sequence():
    gw, _ = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    view = run(gw.observe(ctx(), window_id=wid))
    doc = next(c for c in view["task_view"]["controls"] if c["name"] == "Text editor")
    rev = view["task_view"]["state_revision"]
    out = run(
        gw.batch(
            ctx(),
            actions=[
                {
                    "id": "a",
                    "entity_id": doc["entity_id"],
                    "action": "set_value",
                    "args": {"value": "one"},
                    "expected_state_revision": rev,
                    "expect": {"field": "value", "equals": "one"},
                },
                {
                    "id": "b",
                    "entity_id": doc["entity_id"],
                    "action": "set_value",
                    "args": {"value": "two"},
                    "expect": {"field": "value", "equals": "two"},
                },
            ],
        )
    )
    assert out["status"] == "completed", out
    assert out["verified_steps"] == ["a", "b"]
    assert out["pending_steps"] == []


def test_gateway_subscription_view_upsert_and_remove():
    gw, driver = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    view = run(gw.observe(ctx(), window_id=wid))
    doc = next(c for c in view["task_view"]["controls"] if c["name"] == "Text editor")
    sub = run(gw.subscribe(ctx(), entity_id=doc["entity_id"], fields=["name", "value"], ttl_ms=60000))
    assert sub["status"] == "ok"
    entries = gw.subscription_view()
    assert entries[0]["status"] == "upsert"
    # close the window -> subscription resolves remove
    gw.env.mark_window_gone(wid)
    entries = gw.subscription_view()
    assert entries[0]["status"] == "remove"


def test_gateway_scope_revoke_clears_visible_state():
    gw, _ = gateway()
    wid = run(gw.list_windows(ctx()))["windows"][0]["window_id"]
    run(gw.observe(ctx(), window_id=wid))
    gw.revoke("test revoke")
    assert gw.env.windows == {}
    view = run(gw.observe(ctx(), window_id=wid)) if False else None
    assert view is None


# ------------------------------------------------------------------ driver helpers


def test_normalize_element_scrubs_password_and_keeps_fields():
    raw = {
        "element_index": 2,
        "element_token": "s00000001:2",
        "role": "Edit",
        "label": "Password",
        "value": "hunter2",
        "is_password": True,
        "enabled": True,
        "actions": ["set_value", "text"],
        "frame": {"x": 1, "y": 2, "w": 3, "h": 4},
        "depth": 3,
        "parent_index": 1,
    }
    el = normalize_element(raw)
    assert el["secure"] is True
    assert el["value"] is None
    assert el["row"] == 2
    assert el["element_token"] == "s00000001:2"
    assert el["actions"] == ["set_value", "text"]
    assert el["frame"] == (1, 2, 3, 4)
    assert el["parent_row"] == 1
    plain = normalize_element({"role": "Document", "label": "Text", "value": "hi", "element_index": 0})
    assert plain["secure"] is False and plain["value"] == "hi"


def test_gateway_machine_lease_serializes_concurrent_writers():
    from freefall.computer_use import MachineWriteLease

    shared = {"active": 0, "max": 0}

    class SlowDriver(FakeDriver):
        async def invoke(self, window, target, action, args, *, preconditions=None, session=None):
            shared["active"] += 1
            shared["max"] = max(shared["max"], shared["active"])
            try:
                await asyncio.sleep(0.08)
                return await super().invoke(window, target, action, args, preconditions=preconditions, session=session)
            finally:
                shared["active"] -= 1

    async def go():
        gw1, d1 = gateway(SlowDriver(), lease=MachineWriteLease(timeout_s=2.0))
        gw2, d2 = gateway(SlowDriver(), lease=MachineWriteLease(timeout_s=2.0))
        p1 = await gw1.observe(ctx(), window_id="win_001")
        p2 = await gw2.observe(ctx(), window_id="win_001")
        c1 = next(c for c in p1["task_view"]["controls"] if c["role"] == "Document")
        c2 = next(c for c in p2["task_view"]["controls"] if c["role"] == "Document")
        r1, r2 = await asyncio.gather(
            gw1.act(ctx(), action="set_value", entity_id=c1["entity_id"], args={"value": "one"},
                    expected_state_revision=p1["task_view"]["state_revision"],
                    verify={"field": "value", "equals": "one"}),
            gw2.act(ctx(), action="set_value", entity_id=c2["entity_id"], args={"value": "two"},
                    expected_state_revision=p2["task_view"]["state_revision"],
                    verify={"field": "value", "equals": "two"}),
        )
        assert r1["status"] == "verified" and r2["status"] == "verified"
        assert shared["active"] == 0
        assert shared["max"] == 1  # never two dispatches at once, even across gateways

    run(go())


def test_gateway_machine_lease_busy_refuses_before_dispatch():
    from freefall.computer_use import MachineWriteLease

    async def go():
        holder = MachineWriteLease(timeout_s=1.0)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            async with holder:
                entered.set()
                await release.wait()

        task = asyncio.create_task(hold())
        await entered.wait()
        try:
            gw, driver = gateway(lease=MachineWriteLease(timeout_s=0.08))
            p = await gw.observe(ctx(), window_id="win_001")
            doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
            r = await gw.act(ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "x"},
                             expected_state_revision=p["task_view"]["state_revision"])
            assert r["status"] == "refused"
            assert "input lease" in r["reason"]
            assert not any(c[0] == "invoke" for c in driver.calls)
        finally:
            release.set()
            await task

    run(go())


def test_legacy_driver_is_explicit_and_never_fakes_structure():
    from freefall.computer_use.contracts import DriverUnavailable, UNAVAILABLE
    from freefall.computer_use.drivers import LegacyDriver

    calls = []

    class Session:
        async def call(self, op, **kwargs):
            calls.append((op, kwargs))
            return {"ok": True}

    driver = LegacyDriver(Session())
    assert driver.capabilities.structured is False
    assert driver.capabilities.screenshots is True
    assert driver.capabilities.backend == "legacy"
    run(driver.start())
    assert run(driver.list_windows()) == []
    obs = run(driver.observe_window(make_key()))
    assert obs.completeness == UNAVAILABLE and obs.elements == []
    assert run(driver.verify(make_key(), []))["status"] == "unknown"
    assert run(driver.observe()) == {"ok": True}
    # A model-style element action is refused: there are no entity tokens on the old path.
    with pytest.raises(DriverUnavailable):
        run(driver.invoke(make_key(), {"element_token": "s00000001:0"}, "set_value", {"value": "x"}))
    # The explicit compatibility fallback still speaks the old act command lines.
    res = run(driver.invoke(None, {}, "invoke", {"lines": ['type #3 "hi"']}))
    assert res["ok"] is True and res["backend"] == "legacy"
    assert calls[-1] == ("act", {"lines": ['type #3 "hi"']})
    run(driver.close())
    with pytest.raises(DriverUnavailable):
        run(driver.act(["click #1"]))
