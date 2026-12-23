"""V2-R1/R2/R4 shared-gateway tests: write-ahead journal, lease revalidation,
attempt/scope fencing, annotations, presentation events, batch freshness and
the continuous refresh coordinator (mock driver, no OS input)."""

from __future__ import annotations

import asyncio
import json

import pytest

from freefall.computer_use import TaskContext
from test_computer_use_v2 import FakeDriver, ctx, gateway, run


def test_journal_prepare_failure_blocks_dispatch_and_driver_error_is_unknown():
    seen: list[str] = []

    class RecordingDriver(FakeDriver):
        async def invoke(self, window, target, action, args, *, preconditions=None, session=None):
            seen.append("invoke")
            return await super().invoke(window, target, action, args, preconditions=preconditions, session=session)

    async def go():
        gw, driver = gateway(
            RecordingDriver(),
            on_prepare=lambda record: (_ for _ in ()).throw(RuntimeError("disk full")),
        )
        p = await gw.observe(ctx(), window_id="win_001")
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        r = await gw.act(ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "x"},
                         expected_state_revision=p["task_view"]["state_revision"],
                         verify={"field": "value", "equals": "x"})
        assert r["status"] == "refused"
        assert "journal unavailable" in r["reason"]
        assert seen == [] and not any(c[0] == "invoke" for c in driver.calls)

    run(go())

    order: list[str] = []
    terminals: list[dict] = []

    class ExplodingDriver(FakeDriver):
        async def invoke(self, window, target, action, args, *, preconditions=None, session=None):
            order.append("invoke")
            raise RuntimeError("transport died")

    async def go2():
        gw, _ = gateway(
            ExplodingDriver(),
            on_prepare=lambda record: order.append("prepare"),
            on_action=lambda record: terminals.append(dict(record)),
        )
        p = await gw.observe(ctx(), window_id="win_001")
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        r = await gw.act(ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "x"},
                         expected_state_revision=p["task_view"]["state_revision"])
        assert r["status"] == "unknown" and r["effect"] == "unconfirmed"
        assert order == ["prepare", "invoke"]
        assert terminals and terminals[-1]["status"] == "unknown"
        assert terminals[-1]["action_id"] == r["action_id"]

    run(go2())


def test_act_revalidates_write_permission_inside_machine_lease():
    from freefall.computer_use import MachineWriteLease

    async def go():
        holder = MachineWriteLease(timeout_s=1.0)
        entered = asyncio.Event()
        release = asyncio.Event()
        allowed = {"write": True}

        async def hold():
            async with holder:
                entered.set()
                await release.wait()

        task = asyncio.create_task(hold())
        await entered.wait()
        try:
            gw, driver = gateway(authorize_write=lambda c: allowed["write"])
            p = await gw.observe(ctx(), window_id="win_001")
            doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
            call = asyncio.create_task(
                gw.act(ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "x"},
                       expected_state_revision=p["task_view"]["state_revision"])
            )
            await asyncio.sleep(0.05)
            # Pause/revise happens while the action is queued for the lease.
            allowed["write"] = False
            release.set()
            r = await call
            assert r["status"] == "refused"
            assert not any(c[0] == "invoke" for c in driver.calls)
        finally:
            release.set()
            await task

    run(go())


def test_scope_generation_fencing_and_attempt_context():
    async def go():
        seen_attempts: list[str | None] = []
        gw, driver = gateway(authorize_write=lambda c: (seen_attempts.append(c.attempt_id) or True))
        c0 = TaskContext("t1", 0, origin="s_app", attempt_id="att-a", scope_generation=0)
        lw = await gw.list_windows(c0)
        wid = lw["windows"][0]["window_id"]
        p = await gw.observe(c0, window_id=wid)
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        gw.set_scope_generation(1)
        from freefall.computer_use.contracts import Refused

        with pytest.raises(Refused, match="scope generation"):
            await gw.act(c0, action="set_value", entity_id=doc["entity_id"], args={"value": "x"})
        assert seen_attempts == []
        c1 = TaskContext("t1", 0, origin="s_app", attempt_id="att-b", scope_generation=1)
        lw = await gw.list_windows(c1)
        p = await gw.observe(c1, window_id=lw["windows"][0]["window_id"])
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        r2 = await gw.act(c1, action="set_value", entity_id=doc["entity_id"], args={"value": "y"},
                          expected_state_revision=p["task_view"]["state_revision"],
                          verify={"field": "value", "equals": "y"})
        assert r2["status"] == "verified"
        assert seen_attempts and seen_attempts[-1] == "att-b"

    run(go())


def test_annotate_bounds_safety_follow_and_presentation_events():
    async def go():
        gw, driver = gateway()
        wid = (await gw.list_windows(ctx()))["windows"][0]["window_id"]
        p = await gw.observe(ctx(), window_id=wid)
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        pwd = next(c for c in p["task_view"]["controls"] if c.get("secure"))
        r = await gw.annotate(ctx(), entity_id=pwd["entity_id"], label="look")
        assert r["status"] == "refused"
        r = await gw.annotate(ctx(), entity_id=doc["entity_id"], kind="warning-ish", style="warning",
                              label="line1\n\tline2 " + "x" * 300, follow=True, ttl_ms=999999)
        assert r["status"] == "ok" and r["kind"] == "outline" and r["style"] == "warning"
        assert r["ttl_ms"] == 8000
        events = gw.presentation.events_since(0)
        ev = next(e for e in events if e["kind"] == "annotation.upsert")
        ann = ev["annotation"]
        assert "\n" not in ann["label"] and "\t" not in ann["label"] and len(ann["label"]) <= 120
        assert ann["rect"] == {"x": 10, "y": 10, "w": 400, "h": 300}
        assert ann["generation"] == 1 and ann["seq"] >= 1
        driver.elements[0]["frame"] = (40, 50, 120, 30)
        await gw.observe(ctx(), window_id=wid)
        events = gw.presentation.events_since(0)
        follow_ev = [e for e in events if e["kind"] == "annotation.upsert" and e["annotation"]["annotation_id"] == r["annotation_id"]]
        assert len(follow_ev) >= 2 and follow_ev[-1]["annotation"]["rect"] == {"x": 40, "y": 50, "w": 120, "h": 30}
        rr = await gw.annotate(ctx(), op="remove", annotation_id=r["annotation_id"])
        assert rr["status"] == "ok" and gw.presentation.active_annotations() == []
        # Annotation limit per task (8) refuses the ninth.
        for i in range(8):
            rr = await gw.annotate(ctx(), entity_id=doc["entity_id"], annotation_id=f"note-{i}", label=f"n{i}", ttl_ms=5000)
            assert rr["status"] == "ok"
        rr = await gw.annotate(ctx(), entity_id=doc["entity_id"], label="ninth", ttl_ms=5000)
        assert rr["status"] == "refused"
        await gw.annotate(ctx(), op="clear")
        # Action presentation: started then result with entity target; no value leak.
        p = await gw.observe(ctx(), window_id=wid)
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        res = await gw.act(ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "secret-value"},
                           expected_state_revision=p["task_view"]["state_revision"],
                           verify={"field": "value", "equals": "secret-value"})
        assert res["status"] == "verified"
        events = gw.presentation.events_since(0)
        kinds = [e["kind"] for e in events]
        assert "action.started" in kinds and "action.result" in kinds
        started = [e for e in events if e["kind"] == "action.started"][-1]
        result = [e for e in events if e["kind"] == "action.result"][-1]
        assert result["outcome"] == "verified"
        assert started["target"]["rect"]["w"] > 0 and started["target"]["visible"] is True
        assert "secret-value" not in json.dumps(events, ensure_ascii=False)

    run(go())


def test_batch_fresh_requires_and_safe_stop_on_failure():
    async def go():
        gw, _ = gateway()
        wid = (await gw.list_windows(ctx()))["windows"][0]["window_id"]
        p = await gw.observe(ctx(), window_id=wid)
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        rev = p["task_view"]["state_revision"]
        out = await gw.batch(ctx(), actions=[
            {"id": "s1", "entity_id": doc["entity_id"], "action": "set_value", "args": {"value": "ready"},
             "expected_state_revision": rev, "expect": {"field": "value", "equals": "ready"}},
            {"id": "s2", "entity_id": doc["entity_id"], "action": "set_value", "args": {"value": "done"},
             "requires": [{"element": {"selector": {"role": "Document"}, "value_equals": "ready"}}],
             "expect": {"field": "value", "equals": "done"}},
        ])
        assert out["status"] == "completed" and out["verified_steps"] == ["s1", "s2"]
        p = await gw.observe(ctx(), window_id=wid)
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        out = await gw.batch(ctx(), actions=[
            {"id": "a", "entity_id": doc["entity_id"], "action": "set_value", "args": {"value": "actual"},
             "expect": {"field": "value", "equals": "different"}},
            {"id": "b", "entity_id": doc["entity_id"], "action": "set_value", "args": {"value": "never"}},
        ], stop_on_failure=False)
        assert out["status"] == "stopped"
        assert "b" in out["pending_steps"]
        assert [r["id"] for r in out["results"]] == ["a"]

    run(go())


def test_refresh_coordinator_updates_subscription_without_model_observe():
    async def go():
        gw, driver = gateway()
        gw.start_refresh(interval_s=0.05)
        try:
            wid = (await gw.list_windows(ctx()))["windows"][0]["window_id"]
            p = await gw.observe(ctx(), window_id=wid)
            doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
            sub = await gw.subscribe(ctx(), entity_id=doc["entity_id"], fields=["value"], ttl_ms=60000)
            assert sub["status"] == "ok"
            coordinator = gw.coordinator
            for _ in range(100):
                coordinator.mark_dirty(wid)
            assert coordinator.coalesced >= 99
            driver.elements[0]["value"] = "changed-by-user"
            deadline = asyncio.get_running_loop().time() + 2.0
            seen = None
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.05)
                entries = gw.subscription_view()
                if entries and entries[0].get("fields", {}).get("value") == "changed-by-user":
                    seen = entries[0]
                    break
            assert seen is not None and seen["fresh"] is True
            assert coordinator.refreshes >= 1
            gw.clear_task("t1")
            assert gw.subscription_view() == []
            before = coordinator.refreshes
            await asyncio.sleep(0.2)
            assert coordinator.refreshes == before
        finally:
            await gw.close()
        assert gw.coordinator is None

    run(go())


def test_refresh_coordinator_is_idle_without_subscriptions():
    async def go():
        gw, driver = gateway()
        gw.start_refresh(interval_s=0.05)
        try:
            await asyncio.sleep(0.2)
            assert gw.coordinator.refreshes == 0
            assert not any(c[0] == "observe_window" for c in driver.calls)
        finally:
            await gw.close()

    run(go())

# ------------------------------------------------------------ confirmations


def test_confirmation_approval_is_bound_and_consumed_once():
    from freefall.computer_use.gateway import _sensitive_window_action

    async def go():
        requests: list[dict] = []
        records: list[dict] = []

        async def confirm(request):
            requests.append(dict(request))
            return True

        gw, driver = gateway(
            request_confirmation=confirm,
            on_action=lambda record: records.append(dict(record)),
        )
        wid = (await gw.list_windows(ctx()))["windows"][0]["window_id"]
        view = await gw.observe(ctx(), window_id=wid)
        delete = next(c for c in view["task_view"]["controls"] if c["name"] == "删除")
        rev = view["task_view"]["state_revision"]
        out = await gw.act(
            ctx(), entity_id=delete["entity_id"], action="invoke",
            expected_state_revision=rev, _allow_sensitive=False,
        )
        assert out["status"] in ("executed_unverified", "verified"), out
        assert len(requests) == 1, requests
        req = requests[0]
        assert req["confirmation_id"].startswith("cfl_")
        assert req["task_id"] == "t1" and req["action"] == "invoke"
        assert "删除" in req["summary"] and "delete" not in req["summary"].lower()
        assert any(c[0] == "invoke" for c in driver.calls)
        assert records and records[-1].get("confirmed") is True
        assert getattr(gw, "_confirmations") == {}
        # A stale replay of the same confirmation id is not accepted.
        assert gw._consume_confirmation(
            req["confirmation_id"], ctx(), action="invoke", rec=None, state=None,
            model_id=None, args={}, expected_state_revision=None, verify=None,
        ) is False
        # Hotkey / launch policy (window actions, not only entity actions).
        out = await gw.act(ctx(), action="launch", args={"name": "powershell"})
        assert out["status"] == "refused" and out["effect"] == "none"
        assert "blocked by policy" in out["reason"]
        status, _why = _sensitive_window_action("hotkey", {"keys": ["win", "l"]})
        assert status == "needs_confirmation"
        out = await gw.act(ctx(), action="hotkey", window_id=wid, args={"keys": ["win", "l"]})
        assert out["status"] in ("executed_unverified", "verified"), out
        assert len(requests) == 2 and requests[-1]["action"] == "hotkey"

    run(go())


def test_confirmation_decline_blocks_dispatch_and_pause_cancels_wait():
    async def go():
        async def decline(_request):
            return False

        gw, driver = gateway(request_confirmation=decline)
        wid = (await gw.list_windows(ctx()))["windows"][0]["window_id"]
        view = await gw.observe(ctx(), window_id=wid)
        delete = next(c for c in view["task_view"]["controls"] if c["name"] == "删除")
        rev = view["task_view"]["state_revision"]
        out = await gw.act(ctx(), entity_id=delete["entity_id"], action="invoke", expected_state_revision=rev)
        assert out["status"] == "refused" and not any(c[0] == "invoke" for c in driver.calls)
        assert "declined" in out["reason"]

        started = asyncio.Event()

        async def wait_forever(_request):
            started.set()
            await asyncio.sleep(30)
            return True

        gw2, driver2 = gateway(request_confirmation=wait_forever)
        wid2 = (await gw2.list_windows(ctx()))["windows"][0]["window_id"]
        view2 = await gw2.observe(ctx(), window_id=wid2)
        delete2 = next(c for c in view2["task_view"]["controls"] if c["name"] == "删除")
        rev2 = view2["task_view"]["state_revision"]
        call = asyncio.create_task(
            gw2.act(ctx(), entity_id=delete2["entity_id"], action="invoke", expected_state_revision=rev2)
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        gw2.cancel_task_confirmations("t1")
        out2 = await asyncio.wait_for(call, timeout=2)
        assert out2["status"] == "refused" and "changed" in out2["reason"]
        assert not any(c[0] == "invoke" for c in driver2.calls)
        gw2.emergency_stop("test stop")
        with pytest.raises(Exception):
            await gw2.list_windows(ctx())

    run(go())


def test_confirmation_rejected_when_target_changed_while_waiting():
    async def go():
        holder = {}

        async def confirm(_request):
            # The user edits the window while the confirmation card is open.
            driver = holder["driver"]
            driver.elements[0]["value"] = "edited while confirming"
            return True

        gw, driver = gateway(request_confirmation=confirm)
        holder["driver"] = driver
        wid = (await gw.list_windows(ctx()))["windows"][0]["window_id"]
        view = await gw.observe(ctx(), window_id=wid)
        delete = next(c for c in view["task_view"]["controls"] if c["name"] == "删除")
        out = await gw.act(
            ctx(), entity_id=delete["entity_id"], action="invoke",
            expected_state_revision=view["task_view"]["state_revision"],
        )
        assert out["status"] == "stale", out
        assert not any(c[0] == "invoke" for c in driver.calls)

    run(go())

def test_gateway_mark_windows_dirty_marks_subscribed_matching_pid_and_coalesces():
    async def go():
        gw, driver = gateway()
        gw.start_refresh(interval_s=5.0)
        try:
            wid = (await gw.list_windows(ctx()))["windows"][0]["window_id"]
            p = await gw.observe(ctx(), window_id=wid)
            doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
            assert (await gw.subscribe(ctx(), entity_id=doc["entity_id"], fields=["value"], ttl_ms=60000))["status"] == "ok"
            coordinator = gw.coordinator
            coordinator.dirty_debounce_s = 0.15
            # Wait for the initial periodic refresh to finish, then measure a
            # dirty-triggered one.
            deadline = asyncio.get_running_loop().time() + 2.0
            while coordinator.refreshes < 1 and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.02)
            assert coordinator.refreshes >= 1
            before = coordinator.refreshes
            marks_before = coordinator.dirty_marks
            coalesced_before = coordinator.coalesced
            assert gw.mark_windows_dirty(9999) == 0
            assert coordinator.dirty_marks == marks_before
            driver.elements[0]["value"] = "changed-by-winevent"
            t0 = asyncio.get_running_loop().time()
            for _ in range(5):
                assert gw.mark_windows_dirty(4242) == 1
            assert coordinator.dirty_marks == marks_before + 5
            assert coordinator.coalesced >= coalesced_before + 4
            seen = None
            deadline = asyncio.get_running_loop().time() + 2.0
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.03)
                entries = gw.subscription_view()
                if entries and entries[0].get("fields", {}).get("value") == "changed-by-winevent":
                    seen = entries[0]
                    break
            assert seen is not None and seen["fresh"] is True
            elapsed = asyncio.get_running_loop().time() - t0
            assert elapsed >= 0.08, elapsed
            assert coordinator.refreshes == before + 1
            # window_ids filter works without a pid.
            assert gw.mark_windows_dirty(window_ids=["win_other"]) == 0
            assert gw.mark_windows_dirty(window_ids=[wid]) == 1
        finally:
            await gw.close()
        assert gw.coordinator is None

    run(go())


def test_cua_drops_application_frame_duplicates():
    from freefall.computer_use.contracts import WindowInfo, WindowKey
    from freefall.computer_use.drivers.cua import drop_frame_host_duplicates

    def win(app, title, pid):
        return WindowInfo(
            key=WindowKey(platform="windows", desktop_session="1", pid=pid, process_start="1", native_window_id="1"),
            title=title, app_name=app,
        )

    rows = [
        win("ApplicationFrameHost.exe", "Calculator", 10),
        win("CalculatorApp.exe", "Calculator", 11),
        win("ApplicationFrameHost.exe", "Settings", 12),  # no app window: keep frame
        win("Notepad.exe", "Notes", 13),
    ]
    out = drop_frame_host_duplicates(rows)
    assert [(w.app_name, w.title) for w in out] == [
        ("CalculatorApp.exe", "Calculator"),
        ("ApplicationFrameHost.exe", "Settings"),
        ("Notepad.exe", "Notes"),
    ]
