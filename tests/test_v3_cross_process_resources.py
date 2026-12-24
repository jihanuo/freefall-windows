"""V3 cross-process per-resource mutual exclusion tests.

Unit tests cover the named OS mutex primitive, sorted multi-key acquisition,
re-entrant lease reference counting, timeout/cancellation cleanup and the
default-off behavior. Real two-process tests launch a small child interpreter
that acquires and holds a write resource key, then verify that:

- the parent's conflicting write times out with ``ResourceTimeout`` (and the
  Gateway maps it to a ``refused`` / ``resource_busy`` response);
- a disjoint key is acquired immediately while the conflicting key is held;
- after the child releases, the parent acquires the key successfully.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from freefall.computer_use import TaskContext
from freefall.computer_use.locking import (
    RESOURCE_MUTEX_PREFIX,
    NamedResourceMutex,
    active_resource_gates,
    resource_mutex_name,
)
from freefall.computer_use.resources import (
    READ,
    WRITE,
    ResourceRequest,
    ResourceScheduler,
    ResourceTimeout,
)
import freefall.computer_use.resources as resources_mod

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"

CHILD_CODE = r"""
import asyncio, json, sys, time
from freefall.computer_use.resources import ResourceRequest, ResourceScheduler, WRITE

async def main():
    key = sys.argv[1]
    scheduler = ResourceScheduler(cross_process=True)
    lease = None
    try:
        lease = await scheduler.acquire("child", [ResourceRequest(key, WRITE)], timeout_s=5.0)
    except Exception as exc:
        print("ERROR " + json.dumps({"error": type(exc).__name__, "detail": str(exc)[:200]}), flush=True)
        return 2
    try:
        print("HELD " + json.dumps({
            "key": key,
            "pid": __import__("os").getpid(),
            "held_at": time.time(),
        }), flush=True)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, sys.stdin.readline)
    finally:
        lease.release()
    print("RELEASED " + json.dumps({"released_at": time.time()}), flush=True)
    return 0

sys.exit(asyncio.run(main()))
"""


def _unique_key(prefix: str = "window:xp") -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC_DIR) + (os.pathsep + existing if existing else "")
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


class _ChildHolder:
    """Run CHILD_CODE in a real separate interpreter and read its stdout."""

    def __init__(self, key: str):
        self.key = key
        self.proc = subprocess.Popen(
            [sys.executable, "-c", CHILD_CODE, key],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_child_env(),
            cwd=str(REPO_ROOT),
        )
        self._lines: "queue.Queue[str]" = queue.Queue()
        self._stderr: list[str] = []
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self._lines.put(line.rstrip("\r\n"))
        self._lines.put("")

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self._stderr.append(line.rstrip("\r\n"))

    def wait_line(self, prefix: str, timeout: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.kill()
                raise AssertionError(
                    f"child did not print {prefix!r} in {timeout}s; stderr={self._stderr[-5:]}"
                )
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if line == "":
                self.kill()
                raise AssertionError(
                    f"child exited before {prefix!r} (rc={self.proc.poll()}); stderr={self._stderr[-5:]}"
                )
            if line.startswith(prefix):
                return json.loads(line[len(prefix):].strip())
            if line.startswith("ERROR"):
                self.kill()
                raise AssertionError(f"child failed: {line}; stderr={self._stderr[-5:]}")

    def hold(self) -> dict:
        return self.wait_line("HELD ")

    def release(self) -> dict:
        assert self.proc.stdin is not None
        self.proc.stdin.write("release\n")
        self.proc.stdin.flush()
        info = self.wait_line("RELEASED ")
        try:
            self.proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            self.kill()
            raise
        return info

    def kill(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    pass
        except Exception:  # noqa: BLE001
            pass
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass

    def __enter__(self) -> "_ChildHolder":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self.proc.poll() is None:
                try:
                    self.release()
                    return
                except Exception:  # noqa: BLE001
                    pass
            self.kill()
        finally:
            pass


def test_named_mutex_name_default_off_per_call_override_and_reads():
    name = resource_mutex_name("window:unit_1")
    assert name.startswith(RESOURCE_MUTEX_PREFIX)
    assert RESOURCE_MUTEX_PREFIX == "Local\\AivelaRes_"
    assert len(name) == len(RESOURCE_MUTEX_PREFIX) + 64
    assert name == resource_mutex_name("window:unit_1")
    assert name != resource_mutex_name("window:unit_2")

    async def go():
        key = _unique_key()
        default = ResourceScheduler()
        assert default.cross_process is False
        lease = await default.acquire("t1", [ResourceRequest(key, WRITE)])
        assert default.process_holders() == {}  # default off: in-process only
        lease.release()

        # Per-call override opts into the OS mutex even on a default scheduler.
        override = await default.acquire("t1", [ResourceRequest(key, WRITE)], process_wide=True)
        assert default.process_holders() == {key: 1}
        override.release()
        assert default.process_holders() == {}
        assert resource_mutex_name(key) not in active_resource_gates()

        # Reads are not cross-process coordinated (write resources only).
        cross = ResourceScheduler(cross_process=True)
        read_lease = await cross.acquire("t1", [ResourceRequest(key, READ)])
        assert cross.process_holders() == {}
        read_lease.release()
        assert cross.process_holders() == {}

    asyncio.run(go())


def test_cross_process_reentrant_leases_release_by_refcount_and_other_scheduler_blocked():
    async def go():
        key = _unique_key()
        s = ResourceScheduler(cross_process=True)
        l1 = await s.acquire("A", [ResourceRequest(key, WRITE)])
        assert s.process_holders() == {key: 1}
        # Same task re-entrant write lease shares the OS mutex via refcount.
        l2 = await s.acquire("A", [ResourceRequest(key, WRITE)])
        assert s.process_holders() == {key: 1 + 1}
        assert len(s.holders()[key]) == 2
        # A different task in the same scheduler is still excluded.
        with pytest.raises(ResourceTimeout):
            await s.acquire("B", [ResourceRequest(key, WRITE)], timeout_s=0.05)
        # Releasing the first lease leaves the OS mutex held by the second.
        l1.release()
        assert s.process_holders() == {key: 1}
        assert s.holders()[key] == [{"task_id": "A", "mode": "write"}]
        # Another scheduler instance in this same process cannot bypass the
        # in-process gate just because Windows mutexes are thread-reentrant.
        other = ResourceScheduler(cross_process=True)
        t0 = time.monotonic()
        with pytest.raises(ResourceTimeout):
            await other.acquire("C", [ResourceRequest(key, WRITE)], timeout_s=0.08)
        assert time.monotonic() - t0 >= 0.06
        assert other.holders() == {} and other.process_holders() == {}
        l2.release()
        l2.release()  # idempotent
        assert s.holders() == {} and s.process_holders() == {}
        assert resource_mutex_name(key) not in active_resource_gates()
        # Now another scheduler can take it.
        l3 = await other.acquire("C", [ResourceRequest(key, WRITE)], timeout_s=1.0)
        l3.release()
        assert other.process_holders() == {}

    asyncio.run(go())


def test_cross_process_multi_key_sorted_order_and_disjoint_concurrency(monkeypatch):
    order: list[str] = []
    real_cls = resources_mod.NamedResourceMutex

    class RecordingMutex(real_cls):
        def try_acquire(self) -> bool:
            order.append(self.key)
            return super().try_acquire()

    monkeypatch.setattr(resources_mod, "NamedResourceMutex", RecordingMutex)

    async def go():
        token = uuid.uuid4().hex
        k1, k2, k3 = (f"window:order_{token}_{i}" for i in "abc")
        disjoint = _unique_key("window:disjoint")
        s = ResourceScheduler(cross_process=True)
        # Declared out of order; acquired in sorted key order.
        lease = await s.acquire("A", [
            ResourceRequest(k3, WRITE),
            ResourceRequest(k1, WRITE),
            ResourceRequest(k2, WRITE),
        ])
        assert order == sorted([k1, k2, k3])
        assert s.process_holders() == {k1: 1, k2: 1, k3: 1}
        # Disjoint key proceeds immediately while the multi-key lease is held.
        t0 = time.monotonic()
        d = await s.acquire("B", [ResourceRequest(disjoint, WRITE)], timeout_s=1.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        assert disjoint in s.process_holders()
        d.release()
        # Multi-key conflict (opposite order) times out and reserves nothing.
        with pytest.raises(ResourceTimeout):
            await s.acquire("B", [ResourceRequest(k2, WRITE), ResourceRequest(k1, READ)], timeout_s=0.05)
        assert "B" not in json.dumps(s.holders())
        lease.release()
        assert s.holders() == {} and s.process_holders() == {}
        for key in (k1, k2, k3, disjoint):
            assert resource_mutex_name(key) not in active_resource_gates()
        assert order == sorted([k1, k2, k3]) + [disjoint]

    asyncio.run(go())


def test_cross_process_timeout_and_cancel_release_partial_os_mutexes():
    async def go():
        token = uuid.uuid4().hex
        k_first = f"window:partial_{token}_a"
        k_busy = f"window:partial_{token}_b"
        assert sorted([k_first, k_busy]) == [k_first, k_busy]

        # A manual holder (same process, non-reentrant gate) makes k_busy
        # unavailable while k_first is free, forcing partial acquisition.
        blocker = NamedResourceMutex(k_busy)
        assert blocker.try_acquire()
        try:
            s = ResourceScheduler(cross_process=True)
            with pytest.raises(ResourceTimeout):
                await s.acquire("A", [ResourceRequest(k_busy, WRITE), ResourceRequest(k_first, WRITE)],
                                timeout_s=0.06)
            assert s.holders() == {} and s.process_holders() == {}
            assert resource_mutex_name(k_first) not in active_resource_gates()

            # Cancellation while polling for the second key also cleans up.
            task = asyncio.create_task(
                s.acquire("B", [ResourceRequest(k_busy, WRITE), ResourceRequest(k_first, WRITE)])
            )
            await asyncio.sleep(0.06)
            assert not task.done()
            assert s.process_holders() == {k_first: 1}
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert s.holders() == {} and s.process_holders() == {}
            assert resource_mutex_name(k_first) not in active_resource_gates()
            assert s.cancelled_waits >= 1
            # The scheduler is still usable for the free key.
            ok = await s.acquire("C", [ResourceRequest(k_first, WRITE)], timeout_s=0.5)
            ok.release()
            assert s.process_holders() == {}
        finally:
            blocker.release()
        assert resource_mutex_name(k_busy) not in active_resource_gates()

    asyncio.run(go())


def test_real_two_process_conflict_disjoint_and_release():
    key = _unique_key("window:realtwo")
    other_key = _unique_key("window:realtwo_other")
    timings: dict[str, float] = {}
    with _ChildHolder(key) as child:
        held = child.hold()
        assert held["key"] == key and isinstance(held["pid"], int)
        assert held["pid"] != os.getpid()

        async def go():
            s = ResourceScheduler(cross_process=True)
            t0 = time.monotonic()
            with pytest.raises(ResourceTimeout):
                await s.acquire("parent", [ResourceRequest(key, WRITE)], timeout_s=0.35)
            timings["conflict_timeout_s"] = round(time.monotonic() - t0, 4)
            assert timings["conflict_timeout_s"] >= 0.30
            assert s.holders() == {} and s.process_holders() == {}

            # Disjoint key succeeds promptly while the child still holds key.
            t0 = time.monotonic()
            disjoint = await s.acquire("parent", [ResourceRequest(other_key, WRITE)], timeout_s=1.5)
            timings["disjoint_acquire_s"] = round(time.monotonic() - t0, 4)
            assert timings["disjoint_acquire_s"] < 0.5
            disjoint.release()
            assert s.process_holders() == {}
            return s

        scheduler = asyncio.run(go())

        released = child.release()
        assert released["released_at"] >= held["held_at"]

        async def after():
            t0 = time.monotonic()
            lease = await scheduler.acquire("parent", [ResourceRequest(key, WRITE)], timeout_s=2.0)
            timings["post_release_acquire_s"] = round(time.monotonic() - t0, 4)
            lease.release()
            assert scheduler.holders() == {} and scheduler.process_holders() == {}

        asyncio.run(after())
        assert resource_mutex_name(key) not in active_resource_gates()
        assert resource_mutex_name(other_key) not in active_resource_gates()
    print("CROSS_PROCESS_EVIDENCE " + json.dumps({
        "kind": "scheduler_real_two_process",
        "pid_child": held["pid"],
        "pid_parent": os.getpid(),
        "timings_s": timings,
    }, sort_keys=True), flush=True)


def _ctx():
    return TaskContext(task_id="t1", task_revision=0, origin="s_app",
                       attempt_id="att-xp", scope_generation=0)


def test_real_two_process_gateway_refuses_resource_busy_then_succeeds():
    from test_computer_use_v2 import gateway, run

    key = "window:win_001"
    timings: dict[str, float] = {}
    with _ChildHolder(key) as child:
        held = child.hold()
        assert held["key"] == key and held["pid"] != os.getpid()

        async def go():
            gw, driver = gateway(cross_process_resources=True, scheduler_timeout_s=0.30)
            assert gw.capabilities["resource_scheduler"]["cross_process"] is True
            assert gw.scheduler.process_holders() == {}
            p = await gw.observe(_ctx(), window_id="win_001")
            doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
            t0 = time.monotonic()
            out = await gw.act(
                _ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "blocked"},
                expected_state_revision=p["task_view"]["state_revision"],
            )
            timings["gateway_busy_refusal_s"] = round(time.monotonic() - t0, 4)
            assert out["status"] == "refused"
            assert out["error_kind"] == "resource_busy"
            assert "resources busy" in out["reason"]
            assert not any(c[0] == "invoke" for c in driver.calls)
            assert gw.scheduler.holders() == {} and gw.scheduler.process_holders() == {}
            return gw

        gw = asyncio.run(go())
        child.release()

        async def after():
            p = await gw.observe(_ctx(), window_id="win_001")
            doc = next(c for c in p["task_view"]["controls"] if c["role"] == "Document")
            t0 = time.monotonic()
            out = await gw.act(
                _ctx(), action="set_value", entity_id=doc["entity_id"], args={"value": "released"},
                expected_state_revision=p["task_view"]["state_revision"],
                verify={"field": "value", "equals": "released"},
            )
            timings["gateway_after_release_s"] = round(time.monotonic() - t0, 4)
            assert out["status"] == "verified"
            assert gw.scheduler.holders() == {} and gw.scheduler.process_holders() == {}

        run(after())
        assert resource_mutex_name(key) not in active_resource_gates()
    print("CROSS_PROCESS_EVIDENCE " + json.dumps({
        "kind": "gateway_real_two_process",
        "pid_child": held["pid"],
        "pid_parent": os.getpid(),
        "timings_s": timings,
    }, sort_keys=True), flush=True)
