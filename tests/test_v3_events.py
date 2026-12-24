"""V3 unified EventStream tests: envelope schema, contiguous seq, snapshot +
delta consumption, gap/eviction resync, attempt_id requirement and payload
bounds (no external model/desktop)."""

from __future__ import annotations

import threading

import pytest

from freefall.events import (
    EVENT_SCHEMA_VERSION,
    EventError,
    EventStream,
    envelope_from_dict,
)


def test_envelope_has_guide_fields_and_contiguous_seq():
    ticks = iter([10.0, 10.5, 11.0])
    stream = EventStream("sess_1", clock=lambda: next(ticks), wall_clock=lambda: 1798000000.0)
    e1 = stream.publish("speech.partial", payload={"utterance_id": "u1", "text": "你好"})
    e2 = stream.publish("task.updated", task_id="t1", revision=2, payload={"phase": "running"})
    e3 = stream.publish("control.revoked", task_id="t1", revision=2, payload={"reason": "stop"})
    assert [e1.seq, e2.seq, e3.seq] == [1, 2, 3]
    assert e1.schema_version == EVENT_SCHEMA_VERSION
    assert e1.event_id == "evt_1" and e2.event_id == "evt_2"
    assert e1.monotonic_ms == 10000.0 and e2.monotonic_ms == 10500.0
    assert e1.utc_ms == 1798000000.0 * 1000.0
    d = e2.as_dict()
    for key in ("schema_version", "event_id", "seq", "session_id", "task_id", "revision",
                "attempt_id", "monotonic_ms", "utc_ms", "kind", "payload"):
        assert key in d
    assert d["task_id"] == "t1" and d["revision"] == 2 and d["attempt_id"] is None
    assert envelope_from_dict(d).as_dict() == d


def test_action_events_require_attempt_id():
    stream = EventStream("s")
    with pytest.raises(EventError):
        stream.publish("action.started", task_id="t1", revision=0, payload={"action_id": "a1"})
    with pytest.raises(EventError):
        stream.publish("action.result", task_id="t1", revision=0, attempt_id="", payload={})
    ok = stream.publish("action.started", task_id="t1", revision=0, attempt_id="att_1",
                        payload={"action_id": "a1", "operation": "set_value"})
    assert ok.attempt_id == "att_1" and stream.seq == 1  # failed calls did not consume seq


def test_snapshot_and_consume_delta_resync_on_future_or_trimmed_cursor():
    stream = EventStream("s", max_events=8)
    for i in range(1, 6):
        stream.publish("speech.partial", payload={"i": i})
    snap = stream.snapshot()
    assert snap["seq"] == 5 and snap["first_seq"] == 1 and len(snap["events"]) == 5
    # Normal incremental consumption from snapshot cursor.
    stream.publish("speech.final", payload={"text": "done"})
    out = stream.consume(snap["seq"])
    assert out["resync_required"] is False and [e["seq"] for e in out["events"]] == [6]
    assert out["events"][0]["kind"] == "speech.final"
    # Nothing new.
    empty = stream.consume(6)
    assert empty["resync_required"] is False and empty["events"] == []
    # Future cursor (client saw events this server does not have) -> resync.
    future = stream.consume(99)
    assert future["resync_required"] is True and future["snapshot"]["seq"] == 6
    # Ring eviction: oldest events are gone; a cursor before first_seq-1 resyncs.
    for i in range(7, 22):
        stream.publish("speech.partial", payload={"i": i})
    assert stream.seq == 21 and stream.first_seq() == 14
    trimmed = stream.consume(0)
    assert trimmed["resync_required"] is True
    assert trimmed["snapshot"]["first_seq"] == 14 and trimmed["snapshot"]["seq"] == 21
    fresh = stream.consume(20)
    assert fresh["resync_required"] is False and [e["seq"] for e in fresh["events"]] == [21]
    limited = stream.consume(13, limit=3)
    assert [e["seq"] for e in limited["events"]] == [14, 15, 16]


def test_payload_is_bounded_sanitized_and_validated():
    stream = EventStream("s")
    ev = stream.publish("speech.partial", payload={"text": "x" * 5000, "n": 1, "nested": {"ok": True}})
    assert len(ev.payload["text"]) == 2000 and ev.payload["n"] == 1 and ev.payload["nested"]["ok"] is True
    with pytest.raises(EventError):
        stream.publish("", payload={})
    with pytest.raises(EventError):
        stream.publish("task.updated", payload=["not", "object"])
    with pytest.raises(EventError):
        stream.publish("task.updated", revision=-1)
    with pytest.raises(EventError):
        stream.publish("task.updated", revision=True)
    with pytest.raises(EventError):
        stream.publish("task.updated", task_id="")
    with pytest.raises(EventError):
        stream.publish("task.updated", payload={f"k{i}": "z" * 2000 for i in range(10)})


def test_events_filter_and_concurrent_publish_are_sequenced():
    stream = EventStream("s")
    for i in range(30):
        stream.publish("task.updated", task_id="t1" if i % 2 else "t2", payload={"i": i})

    def worker(n):
        for j in range(10):
            stream.publish("speech.partial", payload={"w": n, "j": j})

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    snap = stream.snapshot()
    seqs = [e["seq"] for e in snap["events"]]
    assert seqs == list(range(1, 71))
    assert len(stream.events(task_id="t1")) == 15
    assert len(stream.events(kind="speech.partial")) == 40
