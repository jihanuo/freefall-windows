"""V3 unified event envelope and reconnectable stream (guide section 11).

All V3 event producers can record into one sequenced stream with a common
envelope:

    schema_version, event_id, seq, session_id, task_id, revision, attempt_id,
    monotonic_ms, utc_ms, kind, payload

Rules implemented here:

- ``seq`` is strictly contiguous per stream; a consumer reconnecting with a
  stale/too-new/trimmed ``since_seq`` gets ``resync_required`` plus a fresh
  snapshot instead of silently missing events;
- execution events (``action.started``/``action.result``) require an
  ``attempt_id`` — no execute event can claim a task without an immutable
  attempt identity;
- payloads are bounded JSON-safe data (no raw secrets, no COM objects);
- events are kept in memory only, bounded; durable business facts remain in
  the existing TaskJournal/PresentationHub, not duplicated here.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable

EVENT_SCHEMA_VERSION = 1
MAX_EVENT_PAYLOAD_CHARS = 2000
DEFAULT_RING_SIZE = 1024

# Event kinds named by the V3 guide (new kinds may be added; unknown kinds are
# allowed only if explicit? keep a set for documentation/validation of attempts).
SPEECH_KINDS = ("speech.partial", "speech.stable", "speech.final", "speech.error")
INTERACTION_KINDS = ("interaction.intent",)
TASK_KINDS = ("task.updated",)
ACTION_KINDS = ("action.started", "action.result")
CONTEXT_KINDS = ("entity.updated", "entity.invalidated")
ANNOTATION_KINDS = ("annotation.upsert", "annotation.remove", "annotation.clear")
CONTROL_KINDS = ("control.revoked",)
EXECUTION_KINDS = frozenset(ACTION_KINDS)
KNOWN_KINDS = frozenset(
    SPEECH_KINDS + INTERACTION_KINDS + TASK_KINDS + ACTION_KINDS + CONTEXT_KINDS
    + ANNOTATION_KINDS + CONTROL_KINDS + ("scope.reset", "needs_confirmation", "action.result")
)


class EventError(ValueError):
    """Malformed event envelope or payload."""


def _safe_payload(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return str(value)[:200]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:MAX_EVENT_PAYLOAD_CHARS]
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:64]:
            key = str(k)[:80]
            out[key] = _safe_payload(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_safe_payload(v, depth + 1) for v in list(value)[:64]]
    return str(value)[:200]


def _payload_text(payload: dict) -> str:
    try:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception as exc:  # noqa: BLE001
        raise EventError("event payload is not JSON-serializable") from exc


@dataclass(frozen=True)
class EventEnvelope:
    event_id: str
    kind: str
    seq: int
    session_id: str
    monotonic_ms: float
    utc_ms: float
    task_id: str | None = None
    revision: int | None = None
    attempt_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = EVENT_SCHEMA_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "seq": int(self.seq),
            "session_id": self.session_id,
            "task_id": self.task_id,
            "revision": self.revision,
            "attempt_id": self.attempt_id,
            "monotonic_ms": round(float(self.monotonic_ms), 3),
            "utc_ms": round(float(self.utc_ms), 3),
            "kind": self.kind,
            "payload": dict(self.payload),
        }


class EventStream:
    """Bounded, sequenced in-memory event stream with snapshot/resync."""

    def __init__(self, session_id: str, *, max_events: int = DEFAULT_RING_SIZE,
                 clock=time.monotonic, wall_clock=time.time):
        self.session_id = str(session_id or "session")
        self.max_events = max(8, int(max_events))
        self.clock = clock
        self.wall_clock = wall_clock
        self._events: deque[EventEnvelope] = deque(maxlen=self.max_events)
        self._seq = 0
        self._lock = threading.RLock()

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    def first_seq(self) -> int:
        with self._lock:
            return self._events[0].seq if self._events else 0

    def publish(
        self,
        kind: str,
        *,
        payload: dict[str, Any] | None = None,
        task_id: str | None = None,
        revision: int | None = None,
        attempt_id: str | None = None,
        event_id: str | None = None,
    ) -> EventEnvelope:
        k = str(kind or "").strip()
        if not k or len(k) > 80:
            raise EventError("event kind must be a short non-empty string")
        if k in EXECUTION_KINDS and (not isinstance(attempt_id, str) or not attempt_id.strip()):
            raise EventError(f"{k} requires an attempt_id")
        if task_id is not None and (not isinstance(task_id, str) or not task_id.strip()):
            raise EventError("task_id must be a non-empty string or null")
        if revision is not None and (isinstance(revision, bool) or not isinstance(revision, int) or revision < 0):
            raise EventError("revision must be a non-negative integer or null")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise EventError("payload must be an object")
        clean = _safe_payload(payload)
        if len(_payload_text(clean)) > MAX_EVENT_PAYLOAD_CHARS * 4:
            raise EventError("event payload is too large")
        with self._lock:
            self._seq += 1
            seq = self._seq
            ev = EventEnvelope(
                event_id=event_id or f"evt_{seq}",
                kind=k,
                seq=seq,
                session_id=self.session_id,
                task_id=task_id.strip() if isinstance(task_id, str) else None,
                revision=revision,
                attempt_id=attempt_id.strip() if isinstance(attempt_id, str) else None,
                monotonic_ms=self.clock() * 1000.0,
                utc_ms=self.wall_clock() * 1000.0,
                payload=clean,
            )
            self._events.append(ev)
            return ev

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            events = [e.as_dict() for e in self._events]
            seq = self._seq
            first = self._events[0].seq if self._events else 0
        return {
            "schema_version": EVENT_SCHEMA_VERSION,
            "session_id": self.session_id,
            "seq": seq,
            "first_seq": first,
            "events": events,
        }

    def consume(self, since_seq: int = 0, *, limit: int = 256) -> dict[str, Any]:
        """Return events after ``since_seq`` or a fresh snapshot on a gap.

        A gap exists when the client saw a future sequence, or the requested
        cursor is older than the retained ring. On gap: ``resync_required`` is
        true and ``snapshot`` contains the current retained state so the client
        can replace its local view before applying new deltas.
        """
        try:
            since = int(since_seq)
        except (TypeError, ValueError):
            since = -1
        if since < 0:
            return {
                "schema_version": EVENT_SCHEMA_VERSION,
                "session_id": self.session_id,
                "from_seq": since_seq,
                "seq": self.seq,
                "events": [],
                "resync_required": True,
                "snapshot": self.snapshot(),
            }
        with self._lock:
            seq = self._seq
            first = self._events[0].seq if self._events else 0
            if since > seq or (first and since < first - 1):
                return {
                    "schema_version": EVENT_SCHEMA_VERSION,
                    "session_id": self.session_id,
                    "from_seq": since,
                    "seq": seq,
                    "events": [],
                    "resync_required": True,
                    "snapshot": self.snapshot(),
                }
            events = [e.as_dict() for e in self._events if e.seq > since]
            if limit > 0:
                events = events[:max(0, int(limit))]
            return {
                "schema_version": EVENT_SCHEMA_VERSION,
                "session_id": self.session_id,
                "from_seq": since,
                "seq": seq,
                "events": events,
                "resync_required": False,
            }

    def events(self, *, kind: str | None = None, task_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = [e.as_dict() for e in self._events]
        if kind is not None:
            rows = [r for r in rows if r["kind"] == kind]
        if task_id is not None:
            rows = [r for r in rows if r["task_id"] == task_id]
        return rows


def envelope_from_dict(data: dict[str, Any]) -> EventEnvelope:
    """Validate a serialized envelope (snapshot/consumer input)."""
    if not isinstance(data, dict):
        raise EventError("event envelope must be an object")
    required = ("event_id", "kind", "seq", "session_id", "monotonic_ms", "utc_ms")
    if any(k not in data for k in required):
        raise EventError("event envelope is missing required fields")
    return EventEnvelope(
        event_id=str(data["event_id"]),
        kind=str(data["kind"]),
        seq=int(data["seq"]),
        session_id=str(data["session_id"]),
        task_id=data.get("task_id"),
        revision=data.get("revision"),
        attempt_id=data.get("attempt_id"),
        monotonic_ms=float(data["monotonic_ms"]),
        utc_ms=float(data["utc_ms"]),
        payload=dict(data.get("payload") or {}),
        schema_version=int(data.get("schema_version", EVENT_SCHEMA_VERSION)),
    )


__all__ = [
    "ACTION_KINDS",
    "ANNOTATION_KINDS",
    "CONTEXT_KINDS",
    "CONTROL_KINDS",
    "DEFAULT_RING_SIZE",
    "EVENT_SCHEMA_VERSION",
    "EXECUTION_KINDS",
    "EventEnvelope",
    "EventError",
    "EventStream",
    "INTERACTION_KINDS",
    "KNOWN_KINDS",
    "MAX_EVENT_PAYLOAD_CHARS",
    "SPEECH_KINDS",
    "TASK_KINDS",
    "envelope_from_dict",
]
