"""V3 WP5 resource-aware scheduler tests (deterministic asyncio; no real
desktop or parallel OpenCode sessions)."""

from __future__ import annotations

import asyncio

import pytest

from freefall.computer_use.resources import (
    PHYSICAL_INPUT,
    READ,
    WRITE,
    ResourceRequest,
    ResourceScheduler,
    ResourceTimeout,
    UNKNOWN_SERIAL,
    derive_action_resources,
    normalize_path,
    resource_key,
)


def test_reads_share_but_write_is_exclusive():
    async def go():
        s = ResourceScheduler()
        a = await s.acquire("A", [("window:win_1", READ)])
        b = await s.acquire("B", [("window:win_1", READ)])
        assert s.holders()["window:win_1"] == [{"task_id": "A", "mode": "read"}, {"task_id": "B", "mode": "read"}]
        waiting = asyncio.create_task(s.acquire("C", [("window:win_1", WRITE)]))
        await asyncio.sleep(0.02)
        assert not waiting.done() and s.waiting() == 1
        a.release()
        await asyncio.sleep(0.02)
        assert not waiting.done()  # B still reads
        b.release()
        lease_c = await asyncio.wait_for(waiting, timeout=1.0)
        assert s.holders()["window:win_1"] == [{"task_id": "C", "mode": "write"}]
        lease_c.release()
        assert s.holders() == {}

    asyncio.run(go())


def test_independent_targets_overlap_in_time_and_same_document_writes_mutual_exclude():
    async def go():
        s = ResourceScheduler()
        overlap = asyncio.Event()
        finished = []

        async def task_a():
            lease = await s.acquire("A", [("document:C:/Docs/a.docx", WRITE)])
            try:
                overlap.set()
                await asyncio.wait_for(overlap.wait(), 1.0)
                await asyncio.sleep(0.02)
                finished.append("A")
            finally:
                lease.release()

        async def task_b():
            lease = await s.acquire("B", [("document:C:/Docs/b.xlsx", READ)])
            try:
                overlap.set()
                await asyncio.wait_for(overlap.wait(), 1.0)
                await asyncio.sleep(0.02)
                finished.append("B")
            finally:
                lease.release()

        await asyncio.gather(task_a(), task_b())
        assert sorted(finished) == ["A", "B"]

        # Same document via different spellings: only one writer at a time.
        order = []

        async def writer(name, path, delay):
            lease = await s.acquire(name, [("document:" + path, WRITE)])
            try:
                order.append(f"{name}:start")
                await asyncio.sleep(delay)
                order.append(f"{name}:end")
            finally:
                lease.release()

        await asyncio.gather(writer("W1", r"C:\Docs\Report.docx", 0.03),
                             writer("W2", "c:/docs/report.docx", 0.01))
        assert order in (["W1:start", "W1:end", "W2:start", "W2:end"],
                         ["W2:start", "W2:end", "W1:start", "W1:end"])
        assert normalize_path(r"C:\Docs\Report.docx") == normalize_path("c:/docs/./report.docx")

    asyncio.run(go())


def test_cancel_waiter_leaves_no_lock_or_waiter_leak():
    async def go():
        s = ResourceScheduler()
        holder = await s.acquire("A", [(PHYSICAL_INPUT, WRITE)])
        waiter = asyncio.create_task(s.acquire("B", [(PHYSICAL_INPUT, WRITE)]))
        await asyncio.sleep(0.02)
        assert s.waiting() == 1
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert s.waiting() == 0 and s.held_by("A") == [PHYSICAL_INPUT]
        assert s.held_by("B") == []
        holder.release()
        assert s.holders() == {}
        nxt = await asyncio.wait_for(s.acquire("B", [(PHYSICAL_INPUT, WRITE)]), timeout=1.0)
        nxt.release()
        assert s.holders() == {} and s.cancelled_waits >= 1

    asyncio.run(go())


def test_multi_resource_fixed_order_timeout_and_release_idempotent():
    async def go():
        s = ResourceScheduler()
        # Opposite declaration order still resolves in sorted key order: B
        # waits on A's lease instead of deadlocking.
        a = await s.acquire("A", [("doc:read", READ), ("window:w2", WRITE), ("window:w1", WRITE)])
        b_task = asyncio.create_task(s.acquire("B", [("doc:read", READ), ("window:w1", READ), ("window:w2", READ)]))
        await asyncio.sleep(0.02)
        assert not b_task.done()
        a.release()
        b = await asyncio.wait_for(b_task, 1.0)
        b.release()
        # Timeout returns without reserving anything.
        holder = await s.acquire("A", [("window:w1", WRITE)])
        with pytest.raises(ResourceTimeout):
            await s.acquire("C", [("window:w1", READ)], timeout_s=0.05)
        assert s.waiting() == 0 and s.held_by("C") == [] and s.held_by("A") == ["window:w1"]
        holder.release()
        holder.release()  # idempotent
        assert s.holders() == {}

    asyncio.run(go())


def test_unknown_resources_serialise_conservatively_and_derivation_rules():
    async def go():
        s = ResourceScheduler()
        a = await s.acquire("A", derive_action_resources("mystery_action", window_id="win_1"))
        assert s.held_by("A") == [UNKNOWN_SERIAL]
        b_task = asyncio.create_task(s.acquire("B", derive_action_resources("another_action")))
        await asyncio.sleep(0.02)
        assert not b_task.done()  # unknown resources never overlap
        a.release()
        b = await asyncio.wait_for(b_task, 1.0)
        b.release()

    asyncio.run(go())


def test_action_resource_derivation_separates_reads_writes_and_physical_input():
    read = derive_action_resources("observe", window_id="win_1", document_id="C:/Docs/a.docx")
    assert [(r.key, r.mode) for r in read] == [("window:win_1", READ), ("document:c:/docs/a.docx", READ)]
    write = derive_action_resources("set_value", window_id="win_1", document_id="C:/Docs/a.docx")
    assert ("document:c:/docs/a.docx", WRITE) in [(r.key, r.mode) for r in write]
    assert all(r.key != PHYSICAL_INPUT for r in write)  # background set_value needs no physical input
    click = derive_action_resources("click", window_id="win_1", physical=True)
    keys = {(r.key, r.mode) for r in click}
    assert ("window:win_1", WRITE) in keys and (PHYSICAL_INPUT, WRITE) in keys
    launch = derive_action_resources("launch", app="notepad.exe")
    assert [(r.key, r.mode) for r in launch] == [("app:notepad.exe", WRITE)]
    nav = derive_action_resources("navigate", window_id="win_2", tab_id="tab_7")
    keys = {(r.key, r.mode) for r in nav}
    assert ("tab:tab_7", WRITE) in keys and (PHYSICAL_INPUT, WRITE) in keys
    assert resource_key("document", r"C:\Docs\A.docx") == "document:c:/docs/a.docx"
    assert resource_key("physical", None) == PHYSICAL_INPUT
