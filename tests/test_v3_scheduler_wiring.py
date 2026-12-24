"""V3 WP-D ResourceScheduler wiring tests (shared Freefall + Aivela):
Gateway derives resource leases from the actual target, enforces write
exclusion and physical-input ownership, records holders during dispatch,
maps resource timeouts to a clean refusal, and keeps the opt-in parallel
scheduling switch default-off."""

from __future__ import annotations

import asyncio

import pytest

from freefall.computer_use import TaskContext
from freefall.computer_use.contracts import DriverCapabilities
from freefall.computer_use.gateway import ComputerUseGateway
from freefall.computer_use.locking import DesktopBusy, MachineWriteLease
from freefall.computer_use.resources import (
    PHYSICAL_INPUT,
    READ,
    WRITE,
    ResourceRequest,
    ResourceScheduler,
    ResourceTimeout,
    derive_action_resources,
)
from test_computer_use_v2 import FakeDriver, gateway, run


def ctx():
    return TaskContext(task_id="t1", task_revision=0, origin="s_app",
                       attempt_id="att-res", scope_generation=0)


def test_scheduler_reentrant_leases_release_by_id_and_fixed_order():
    async def go():
        sch = ResourceScheduler()
        l1 = await sch.acquire("t1", [ResourceRequest("window:w1", READ)])
        l2 = await sch.acquire("t1", [ResourceRequest("window:w1", READ)])
        assert l1.lease_id != l2.lease_id
        # Release the second first: the first lease must still be represented.
        l2.release()
        assert sch.holders()["window:w1"] == [{"task_id": "t1", "mode": "read"}]
        # Another task's write still conflicts while lease 1 is held.
        with pytest.raises(ResourceTimeout):
            await sch.acquire("t2", [ResourceRequest("window:w1", WRITE)], timeout_s=0.03)
        l1.release()
        assert sch.holders() == {}
        # Multi-key acquisition is all-or-none and in sorted key order.
        l3 = await sch.acquire("t1", [ResourceRequest("window:b", WRITE), ResourceRequest("window:a", WRITE)])
        assert sorted(sch.holders()) == ["window:a", "window:b"]
        with pytest.raises(ResourceTimeout):
            await sch.acquire("t2", [ResourceRequest("window:b", READ), ResourceRequest("window:z", WRITE)], timeout_s=0.03)
        assert "window:z" not in sch.holders()
        l3.release()
        assert sch.holders() == {}

    asyncio.run(go())


def test_gateway_action_derives_holds_and_releases_resource_leases():
    async def go():
        seen: list[dict] = []

        def prepare(rec):
            seen.append(gw.scheduler.holders())

        gw, driver = gateway(on_prepare=prepare)
        assert gw.scheduler is not None and gw.parallel_scheduling is False
        assert gw.capabilities["resource_scheduler"]["enabled"] is True
        assert gw.capabilities["resource_scheduler"]["parallel_scheduling"] is False
        p = await gw.observe(ctx(), window_id="win_001")
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        r = await gw.act(ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "abc"},
                         expected_state_revision=p["task_view"]["state_revision"],
                         verify={"field": "value", "equals": "abc"})
        assert r["status"] == "verified"
        assert seen and seen[0].get("window:win_001") == [{"task_id": "t1", "mode": "write"}]
        assert gw.scheduler.holders() == {}

        # An invoke (physical-input class) derives both window write and global physical input.
        p2 = await gw.observe(ctx(), window_id="win_001")
        ctrl = next((c for c in p2["task_view"]["controls"]
                     if "invoke" in (c.get("available_actions") or c.get("actions") or [])), None)
        assert ctrl is not None, p2["task_view"]["controls"][:3]
        seen.clear()
        r2 = await gw.act(ctx(), action="invoke", entity_id=ctrl["entity_id"],
                          expected_state_revision=p2["task_view"]["state_revision"])
        assert r2["status"] in ("executed_unverified", "verified", "unknown", "refused")
        if seen:
            assert seen[0].get("window:win_001") == [{"task_id": "t1", "mode": "write"}]
            assert seen[0].get(PHYSICAL_INPUT) == [{"task_id": "t1", "mode": "write"}]
        assert gw.scheduler.holders() == {}

    run(go())


def test_gateway_resource_conflict_returns_refusal_without_dispatch():
    async def go():
        gw, driver = gateway(scheduler_timeout_s=0.05)
        other = await gw.scheduler.acquire("other-task", [ResourceRequest("window:win_001", WRITE)])
        try:
            p = await gw.observe(ctx(), window_id="win_001")
            doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
            out = await gw.act(ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "x"},
                               expected_state_revision=p["task_view"]["state_revision"])
            assert out["status"] == "refused" and out["error_kind"] == "resource_busy"
            assert "resources busy" in out["reason"]
            # No dispatch happened (value unchanged / state revision unchanged).
            obs = await gw.observe(ctx(), window_id="win_001")
            assert next(c for c in obs["task_view"]["controls"] if c["role"] == "Document")["value"] != "x"
        finally:
            other.release()
        assert gw.scheduler.holders() == {}
        # After release the same action succeeds.
        p = await gw.observe(ctx(), window_id="win_001")
        doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
        out = await gw.act(ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "x"},
                           expected_state_revision=p["task_view"]["state_revision"],
                           verify={"field": "value", "equals": "x"})
        assert out["status"] == "verified"

    run(go())


def test_gateway_parallel_switch_default_off_and_physical_input_exclusivity():
    async def go():
        gw, _ = gateway()
        gw.lease = MachineWriteLease(timeout_s=0.05)  # keep the test fast
        req_w1 = [ResourceRequest("window:w1", WRITE)]
        req_w2 = [ResourceRequest("window:w2", WRITE)]

        # Default (parallel_scheduling=False): even a non-physical write holds
        # the global machine lease, so a second writer is blocked.
        async with gw._action_guard("t1", req_w1, physical=False):
            assert gw.scheduler.holders()["window:w1"] == [{"task_id": "t1", "mode": "write"}]
            with pytest.raises(DesktopBusy):
                async with gw.lease:
                    pass
        assert gw.scheduler.holders() == {}

        # Opt-in parallel scheduling: non-physical actions on distinct windows
        # overlap; same-window write conflicts; physical actions still hold the
        # global machine input lease.
        gw.parallel_scheduling = True
        async with gw._action_guard("t1", req_w1, physical=False):
            async with gw._action_guard("t2", req_w2, physical=False):
                assert set(gw.scheduler.holders()) == {"window:w1", "window:w2"}
                async with gw.lease:  # non-physical parallel action does not hold the machine lease
                    pass
            with pytest.raises(ResourceTimeout):
                await gw.scheduler.acquire("t2", req_w1, timeout_s=0.03)
        assert gw.scheduler.holders() == {}
        gw.scheduler_timeout_s = 0.05
        async with gw._action_guard("t1", req_w1 + [ResourceRequest(PHYSICAL_INPUT, WRITE)], physical=True):
            assert gw.scheduler.holders().get(PHYSICAL_INPUT) == [{"task_id": "t1", "mode": "write"}]
            with pytest.raises(DesktopBusy):
                async with gw.lease:
                    pass
        assert gw.scheduler.holders() == {}

    asyncio.run(go())


def test_derived_resources_for_common_actions():
    setv = derive_action_resources("set_value", window_id="win_1")
    assert ("window:win_1", WRITE) in [(r.key, r.mode) for r in setv]
    assert all(r.key == "window:win_1" for r in setv)
    inv = derive_action_resources("invoke", window_id="win_1")
    assert ("physical:input", WRITE) in [(r.key, r.mode) for r in inv]
    doc = derive_action_resources("set_cell", document_id="C:\\Docs\\a.xlsx")
    assert doc[0].key.startswith("document:") and doc[0].mode == WRITE
    read = derive_action_resources("observe", window_id="win_1", document_id="C:\\Docs\\a.xlsx")
    assert all(r.mode == READ for r in read)
