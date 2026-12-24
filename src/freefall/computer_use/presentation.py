"""Trusted presentation projection for the UI (V2-R1 / V2-UI contract).

The runtime publishes bounded, sanitized presentation events: task phases,
action start/result feedback, entity-bound annotations and scope resets.
The model never writes this schema directly: actions come from the gateway's
own dispatch records, annotations from ``desktop_annotate`` after the gateway
resolved the entity under the current task/scope, and the text is always
plain, single-line, length-capped and stripped of control characters.

The model-facing tool schema and the frozen UI contract are documented in
``docs/v2/r1-presentation-contract.md`` with JSON fixtures; this module is
the single producer both the loopback watch stream and tests use.
"""

from __future__ import annotations

import itertools
import time
from collections import deque
from typing import Any

PRESENTATION_SCHEMA_VERSION = 1
MAX_EVENTS = 256
MAX_ANNOTATIONS_GLOBAL = 16
MAX_ANNOTATIONS_PER_TASK = 8
MAX_LABEL_CHARS = 120
MAX_ANNOTATION_TTL_MS = 8000
MIN_ANNOTATION_TTL_MS = 500
ACTION_TTL_MS = 900

ANNOTATION_KINDS = ("outline", "highlight", "pointer", "arrow", "text", "region")
ANNOTATION_STYLES = ("accent", "info", "success", "warning", "danger")
ACTION_LABELS = {
    "set_value": "正在填写",
    "type_text": "正在输入",
    "invoke": "正在点击",
    "click": "正在点击",
    "press_key": "正在按键",
    "hotkey": "正在按键",
    "scroll": "正在滚动",
    "launch": "正在打开",
    "browser_open": "正在打开网页",
    "office_write_range": "正在写入表格",
    "office_replace_paragraph": "正在修改段落",
    "office_insert_table": "正在插入表格",
    "office_save": "正在保存文档",
    "office_save_as": "正在另存文档",
}
RESULT_LABELS = {
    "verified": "已完成",
    "executed_unverified": "已发送，待核验",
    "unknown": "结果待核验",
    "failed": "未完成",
    "refused": "已拒绝",
    "stale": "状态已变化，需重新读取",
    "ambiguous": "目标不唯一",
    "needs_confirmation": "需要确认",
}


def sanitize_label(text: Any, limit: int = MAX_LABEL_CHARS) -> str:
    """Plain single-line label: no control characters, bounded characters."""
    if not isinstance(text, str):
        return ""
    cleaned = "".join(ch if ch.isprintable() and ch not in "\r\n\t" else " " for ch in text)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip()
    return cleaned


def normalize_style(style: Any) -> str:
    value = str(style or "").strip().lower()
    return value if value in ANNOTATION_STYLES else "accent"


def normalize_kind(kind: Any) -> str:
    value = str(kind or "").strip().lower()
    return value if value in ANNOTATION_KINDS else "outline"


def _rect_from_frame(frame: Any) -> dict | None:
    if not isinstance(frame, (list, tuple)) or len(frame) != 4:
        return None
    try:
        x, y, w, h = (int(round(float(v))) for v in frame)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    limit = 2_000_000_000
    if any(abs(v) > limit for v in (x, y, w, h)):
        return None
    return {"x": x, "y": y, "w": w, "h": h}


class PresentationHub:
    """Bounded, sequenced presentation events for one runtime generation."""

    def __init__(self, *, session_generation: int = 1, scope_generation: int = 0):
        self.session_generation = int(session_generation)
        self.scope_generation = int(scope_generation)
        self._seq = itertools.count(1)
        self._events: deque[dict] = deque(maxlen=MAX_EVENTS)
        self._annotations: dict[str, dict] = {}

    # ------------------------------------------------------------- core
    def _emit(self, kind: str, body: dict) -> dict:
        seq = next(self._seq)
        event: dict[str, Any] = {
            "schema_version": PRESENTATION_SCHEMA_VERSION,
            "event_id": f"evt_{seq}",
            "kind": kind,
            "seq": seq,
            "session_generation": self.session_generation,
            "scope_generation": self.scope_generation,
            "ts": round(time.time(), 3),
        }
        event.update(body)
        self._events.append(event)
        return event

    def _target(
        self,
        *,
        entity_id: str | None,
        window_id: str | None,
        state_revision: int | None,
        frame: Any,
        visible: bool = True,
    ) -> dict:
        rect = _rect_from_frame(frame) if visible else None
        return {
            "entity_id": entity_id,
            "window_id": window_id,
            "state_revision": state_revision,
            "rect": rect,
            "coordinate_space": "global_physical_px",
            "visible": bool(visible and rect is not None),
        }

    # ------------------------------------------------------------- actions
    def action_started(
        self,
        *,
        task_id: str,
        task_revision: int,
        action_id: str,
        action: str,
        entity_id: str | None,
        window_id: str | None,
        state_revision: int | None,
        frame: Any,
        label: str | None = None,
        attempt_id: str | None = None,
    ) -> dict:
        target = self._target(
            entity_id=entity_id, window_id=window_id, state_revision=state_revision,
            frame=frame, visible=True,
        )
        text = sanitize_label(label) if label else ACTION_LABELS.get(action, "正在操作")
        return self._emit(
            "action.started",
            {
                "task_id": task_id,
                "task_revision": int(task_revision),
                "action_id": action_id,
                "attempt_id": attempt_id,
                "target": target,
                "presentation": {"label": text or "正在操作", "ttl_ms": ACTION_TTL_MS},
                "outcome": None,
            },
        )

    def action_result(
        self,
        *,
        task_id: str,
        task_revision: int,
        action_id: str,
        action: str,
        status: str,
        entity_id: str | None,
        window_id: str | None,
        state_revision: int | None,
        frame: Any,
        outcome: str | None = None,
        label: str | None = None,
        attempt_id: str | None = None,
    ) -> dict:
        target = self._target(
            entity_id=entity_id, window_id=window_id, state_revision=state_revision,
            frame=frame, visible=True,
        )
        text = sanitize_label(label) if label else RESULT_LABELS.get(status, "状态未知")
        return self._emit(
            "action.result",
            {
                "task_id": task_id,
                "task_revision": int(task_revision),
                "action_id": action_id,
                "attempt_id": attempt_id,
                "target": target,
                "presentation": {"label": text or "状态未知", "ttl_ms": ACTION_TTL_MS},
                "outcome": outcome or status,
            },
        )

    def task_phase(self, *, task_id: str, task_revision: int, phase: str, label: str | None = None) -> dict:
        return self._emit(
            "task.phase",
            {
                "task_id": task_id,
                "task_revision": int(task_revision),
                "phase": str(phase or "unknown")[:32],
                "presentation": {"label": sanitize_label(label) or str(phase or "")[:32], "ttl_ms": 0},
            },
        )

    def needs_confirmation(self, *, task_id: str, task_revision: int, action_id: str | None, label: str) -> dict:
        return self._emit(
            "needs_confirmation",
            {
                "task_id": task_id,
                "task_revision": int(task_revision),
                "action_id": action_id,
                "presentation": {"label": sanitize_label(label) or "需要确认", "ttl_ms": 0},
            },
        )

    # ---------------------------------------------------------- annotations
    def _count_task(self, task_id: str) -> int:
        return sum(1 for a in self._annotations.values() if a.get("task_id") == task_id)

    def annotation_upsert(
        self,
        *,
        task_id: str,
        task_revision: int,
        annotation_id: str,
        entity_id: str | None,
        window_id: str | None,
        state_revision: int | None,
        frame: Any,
        kind: str = "outline",
        style: str = "accent",
        label: str | None = None,
        follow: bool = False,
        ttl_ms: int | None = None,
        response_id: str | None = None,
    ) -> dict:
        ann_id = str(annotation_id or "").strip()
        if not ann_id or len(ann_id) > 128:
            return {"status": "refused", "reason": "annotation_id must be a short string"}
        rect = _rect_from_frame(frame)
        if rect is None:
            return {"status": "refused", "reason": "the entity has no visible rectangle"}
        existing = self._annotations.get(ann_id)
        if existing is None and len(self._annotations) >= MAX_ANNOTATIONS_GLOBAL:
            return {"status": "refused", "reason": "the annotation limit is reached"}
        if existing is None and self._count_task(task_id) >= MAX_ANNOTATIONS_PER_TASK:
            return {"status": "refused", "reason": "the per-task annotation limit is reached"}
        try:
            ttl = int(ttl_ms if ttl_ms is not None else 4000)
        except (TypeError, ValueError):
            ttl = 4000
        ttl = max(MIN_ANNOTATION_TTL_MS, min(ttl, MAX_ANNOTATION_TTL_MS))
        event = self._emit(
            "annotation.upsert",
            {
                "task_id": task_id,
                "task_revision": int(task_revision),
                "annotation": {
                    "annotation_id": ann_id,
                    "entity_id": entity_id,
                    "window_id": window_id,
                    "state_revision": state_revision,
                    "rect": rect,
                    "coordinate_space": "global_physical_px",
                    "visible": True,
                    "kind": normalize_kind(kind),
                    "style": normalize_style(style),
                    "label": sanitize_label(label),
                    "follow": bool(follow),
                    "ttl_ms": ttl,
                    "response_id": str(response_id)[:128] if isinstance(response_id, str) and response_id.strip() else None,
                    "generation": self.session_generation,
                    "seq": 0,
                },
            }
        )
        # The annotation carries the seq of its own event.
        event["annotation"]["seq"] = event["seq"]
        stored = dict(event["annotation"])
        stored["task_id"] = task_id
        stored["task_revision"] = int(task_revision)
        stored["expires_at"] = time.monotonic() + ttl / 1000.0
        stored["window_id"] = window_id
        self._annotations[ann_id] = stored
        return {"status": "ok", "event": event}

    def annotation_remove(self, annotation_id: str, *, task_id: str | None = None, reason: str = "removed") -> dict:
        ann_id = str(annotation_id or "")
        self._annotations.pop(ann_id, None)
        return self._emit("annotation.remove", {"annotation_id": ann_id, "task_id": task_id, "reason": reason[:64]})

    def annotation_clear(self, *, task_id: str | None = None, reason: str = "clear") -> dict:
        if task_id is None:
            self._annotations.clear()
        else:
            self._annotations = {k: v for k, v in self._annotations.items() if v.get("task_id") != task_id}
        event = self._emit(
            "annotation.clear",
            {"task_id": task_id, "reason": reason[:64], "generation": self.session_generation},
        )
        event["seq_cleared"] = event["seq"]
        return event

    def sync_entity(self, entity_id: str, *, rect_frame: Any, window_id: str | None, state_revision: int | None,
                    present: bool) -> list[dict]:
        """Follow subscribed annotations when their entity moves or disappears."""
        emitted: list[dict] = []
        for ann_id, ann in list(self._annotations.items()):
            if ann.get("entity_id") != entity_id or not ann.get("follow"):
                continue
            if not present:
                emitted.append(self.annotation_remove(ann_id, task_id=ann.get("task_id"), reason="entity gone"))
                continue
            rect = _rect_from_frame(rect_frame)
            if rect is None:
                emitted.append(self.annotation_remove(ann_id, task_id=ann.get("task_id"), reason="no rectangle"))
                continue
            if rect != ann.get("rect") or state_revision != ann.get("state_revision"):
                event = self.annotation_upsert(
                    task_id=ann["task_id"],
                    task_revision=int(ann.get("task_revision") or 0),
                    annotation_id=ann_id,
                    entity_id=entity_id,
                    window_id=window_id,
                    state_revision=state_revision,
                    frame=rect_frame,
                    kind=ann.get("kind"),
                    style=ann.get("style"),
                    label=ann.get("label"),
                    follow=True,
                    ttl_ms=ann.get("ttl_ms"),
                    response_id=ann.get("response_id"),
                )
                if event.get("status") == "ok":
                    emitted.append(event["event"])
        return emitted

    def invalidate_response(self, response_id: str, *, reason: str = "response superseded") -> list[dict]:
        """Remove annotations belonging to a cancelled/superseded live answer."""
        rid = str(response_id or "")
        emitted: list[dict] = []
        if not rid:
            return emitted
        for ann_id, ann in list(self._annotations.items()):
            if ann.get("response_id") == rid:
                emitted.append(self.annotation_remove(ann_id, task_id=ann.get("task_id"), reason=reason))
        return emitted

    def drop_task(self, task_id: str) -> None:
        for ann_id, ann in list(self._annotations.items()):
            if ann.get("task_id") == task_id:
                self.annotation_remove(ann_id, task_id=task_id, reason="task ended")

    def expire(self) -> list[dict]:
        now = time.monotonic()
        emitted: list[dict] = []
        for ann_id, ann in list(self._annotations.items()):
            if ann.get("expires_at", 0) <= now:
                emitted.append(self.annotation_remove(ann_id, task_id=ann.get("task_id"), reason="expired"))
        # Drop expired action progress events so a quiet UI is not asked to
        # redraw old targets.
        while self._events:
            head = self._events[0]
            if head.get("kind") in ("action.started", "action.result") and head.get("seq", 0) < (self._events[-1].get("seq", 0) - 64):
                self._events.popleft()
            else:
                break
        return emitted

    def reset_scope(self, reason: str = "scope reset") -> dict:
        """A new scope/session generation: clear live annotations first."""
        self.scope_generation += 1
        for ann_id, ann in list(self._annotations.items()):
            self.annotation_remove(ann_id, task_id=ann.get("task_id"), reason="scope reset")
        self._annotations.clear()
        return self._emit("scope.reset", {"reason": reason[:64], "scope_generation": self.scope_generation})

    def events_since(self, since_seq: int) -> list[dict]:
        try:
            since = int(since_seq)
        except (TypeError, ValueError):
            since = 0
        return [dict(e) for e in self._events if int(e.get("seq", 0)) > since]

    def active_annotations(self) -> list[dict]:
        now = time.monotonic()
        return [dict(a) for a in self._annotations.values() if a.get("expires_at", 0) > now]

    def latest_seq(self) -> int:
        return self._events[-1]["seq"] if self._events else 0


__all__ = [
    "ACTION_LABELS",
    "ACTION_TTL_MS",
    "ANNOTATION_KINDS",
    "ANNOTATION_STYLES",
    "MAX_ANNOTATIONS_GLOBAL",
    "MAX_ANNOTATIONS_PER_TASK",
    "MAX_LABEL_CHARS",
    "PresentationHub",
    "RESULT_LABELS",
    "normalize_kind",
    "normalize_style",
    "sanitize_label",
]
