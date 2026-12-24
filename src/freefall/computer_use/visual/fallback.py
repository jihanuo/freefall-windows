"""V3 WP-C visual fallback orchestrator (OCR-based MVP).

Flow: authorized region capture -> local OCR -> candidate regions -> bounded
Set-of-Marks -> fusion with structured entities -> (via Gateway) coordinate
click -> recapture + OCR read-back verification.

Raw pixels never leave this module; sessions/marks carry metadata only. The
OmniParser v3 icon detector is not installed yet, so this round covers
text-bearing custom-drawn controls; icon-only controls remain unsupported.
"""
from __future__ import annotations

import itertools
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Iterable

from .capture import CaptureError, CaptureMetadata, CaptureResult, ScreenCapture, CaptureDenied
from .coords import Bounds
from .detector import detect_regions, omniparser_v3_status
from .executor import VisualExecutorError, VisualPolicyError, VisualStaleError
from .fusion import FusedCandidate, fuse_structured_and_visual
from .marks import VisualMark, build_marks, render_marks
from .ocr import OcrEngine


class VisualUnavailableError(RuntimeError):
    """The local OCR/capture/executor required by the visual fallback is absent."""


@dataclass(frozen=True)
class VisualCaptureSession:
    session_id: str
    window_id: str
    window_key: str
    window_hwnd: str
    window_pid: int
    window_bounds: tuple[int, int, int, int]
    revision: int
    captured_at_ms: float
    capture: CaptureMetadata
    marks: tuple[VisualMark, ...]
    fused: tuple[FusedCandidate, ...]
    ocr_engine: str
    query: str | None = None
    omniparser: dict | None = None

    def as_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "window_id": self.window_id,
            "capture_revision": self.revision,
            "coordinate_space": "global_physical_px",
            "window_bounds": list(self.window_bounds),
            "marks": [m.as_dict() for m in self.marks],
            "fused": [f.as_dict() for f in self.fused],
            "structured_count": sum(1 for f in self.fused if f.source == "structured"),
            "visual_only_count": sum(1 for f in self.fused if f.source == "visual"),
            "sensitive_mark_count": sum(1 for m in self.marks if m.sensitive),
            "query": self.query,
            "ocr_engine": self.ocr_engine,
            "capture": self.capture.as_dict(),
            "omniparser_v3": self.omniparser or omniparser_v3_status(),
        }


class VisualFallback:
    """Capture + OCR + marks + fusion + click/verify orchestration."""

    def __init__(
        self,
        *,
        capture: ScreenCapture | None = None,
        ocr: OcrEngine | None = None,
        executor: Any = None,
        icon_detector: Any = None,
        max_marks: int = 30,
        ttl_s: float = 10.0,
        clock=time.monotonic,
        sleep=time.sleep,
    ):
        self.capture = capture
        self.ocr = ocr
        self.executor = executor
        self.icon_detector = icon_detector
        self.max_marks = max(1, min(int(max_marks), 60))
        self.ttl_s = max(0.2, float(ttl_s))
        self.clock = clock
        self.sleep = sleep
        self._sessions: dict[str, VisualCaptureSession] = {}
        self._revision = itertools.count(1)
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- probes
    def available(self) -> bool:
        return bool(
            self.capture is not None
            and self.ocr is not None
            and self.ocr.available()
        )

    def can_click(self) -> bool:
        return bool(self.available() and self.executor is not None and self.executor.available())

    def _omniparser(self) -> dict:
        if self.icon_detector is not None:
            desc = getattr(self.icon_detector, "describe", None)
            if callable(desc):
                try:
                    info = desc()
                    if isinstance(info, dict):
                        return info
                except Exception:  # noqa: BLE001
                    pass
        return omniparser_v3_status()

    def describe(self) -> dict:
        omni = self._omniparser()
        icon_ready = bool(omni.get("available")) if self.icon_detector is not None else False
        out: dict = {
            "available": self.available(),
            "can_click": self.can_click(),
            "ocr": self.ocr.describe() if self.ocr is not None else None,
            "executor": self.executor.describe() if self.executor is not None else None,
            "max_marks": self.max_marks,
            "ttl_s": self.ttl_s,
            "omniparser_v3": omni,
            "icon_detection_gate": icon_ready,
            "raw_pixels_leave_module": False,
            "blocked_controls": [] if icon_ready else ["icon-only/no-text controls (OmniParser v3 opt-in not enabled)"],
        }
        return out

    # ---------------------------------------------------------------- locate
    def locate(
        self,
        *,
        window_id: str,
        window_key: str,
        window_hwnd: str,
        window_pid: int,
        bounds: Any,
        structured_entities: Iterable[Any] = (),
        query: str | None = None,
        authorized: bool = False,
        now: float | None = None,
    ) -> VisualCaptureSession:
        """Capture the authorized window region, OCR it, build marks and fuse."""
        if authorized is not True:
            raise CaptureDenied("visual locate requires explicit user authorization")
        if not self.available():
            raise VisualUnavailableError("local OCR or screen capture is not available")
        b = Bounds.from_tuple(bounds)
        try:
            cap: CaptureResult = self.capture.capture_region(b.as_tuple(), authorized=True)
        except CaptureError:
            raise
        origin = (b.x, b.y)
        icon_det = None
        if self.icon_detector is not None:
            try:
                av = getattr(self.icon_detector, "available", None)
                if callable(av) and av():
                    icon_det = self.icon_detector
            except Exception:  # noqa: BLE001
                icon_det = None
        regions = detect_regions(
            cap.image, self.ocr, origin=origin, max_regions=self.max_marks * 2,
            icon_detector=icon_det,
        )
        q = None
        if isinstance(query, str) and query.strip():
            q = query.strip().casefold()
            regions = [
                r for r in regions
                if (not r.sensitive)
                and (q in r.label.casefold() or any(q in n.casefold() for n in r.semantic_names))
            ]
        rev = next(self._revision)
        marks = build_marks(regions, revision=rev, max_marks=self.max_marks)
        fused = fuse_structured_and_visual(structured_entities, marks)
        now_s = time.monotonic() if now is None else float(now)
        session = VisualCaptureSession(
            session_id=f"vis_{rev}_{uuid.uuid4().hex[:6]}",
            window_id=str(window_id),
            window_key=str(window_key),
            window_hwnd=str(window_hwnd),
            window_pid=int(window_pid),
            window_bounds=b.as_tuple(),
            revision=rev,
            captured_at_ms=now_s * 1000.0,
            capture=cap.metadata,
            marks=tuple(marks),
            fused=tuple(fused),
            ocr_engine=str(getattr(self.ocr, "name", "ocr")),
            query=q,
            omniparser=self._omniparser(),
        )
        with self._lock:
            self._prune_locked(now_s)
            self._sessions[str(window_id)] = session
        return session

    def latest_session(self, window_id: str) -> VisualCaptureSession | None:
        with self._lock:
            return self._sessions.get(str(window_id))

    def _prune_locked(self, now_s: float) -> None:
        for wid, session in list(self._sessions.items()):
            if now_s - (session.captured_at_ms / 1000.0) > self.ttl_s:
                self._sessions.pop(wid, None)

    # ---------------------------------------------------------------- target
    def validate_target(
        self,
        *,
        window_id: str,
        mark_id: str,
        expected_revision: int,
        now: float | None = None,
    ) -> tuple[VisualCaptureSession, VisualMark]:
        with self._lock:
            session = self._sessions.get(str(window_id))
            if session is None:
                raise VisualStaleError("no visual capture for this window; locate first")
            now_s = time.monotonic() if now is None else float(now)
            if now_s - (session.captured_at_ms / 1000.0) > self.ttl_s:
                self._sessions.pop(str(window_id), None)
                raise VisualStaleError("visual capture expired; locate again")
            if int(expected_revision) != session.revision:
                raise VisualStaleError(
                    f"visual capture revision is {session.revision}, not {expected_revision}; locate again"
                )
            mark = next((m for m in session.marks if m.mark_id == mark_id), None)
            if mark is None:
                raise VisualStaleError("visual mark is not part of the current capture; locate again")
            return session, mark

    def click(
        self,
        *,
        window_id: str,
        mark_id: str,
        expected_revision: int,
        window_key: str,
        window_bounds: Any,
        now: float | None = None,
    ) -> dict:
        if self.executor is None or not self.executor.available():
            raise VisualUnavailableError("no visual click executor is available")
        session, mark = self.validate_target(
            window_id=window_id, mark_id=mark_id, expected_revision=expected_revision, now=now
        )
        if str(window_key) != session.window_key:
            raise VisualStaleError("the target window identity changed since capture; locate again")
        if tuple(Bounds.from_tuple(window_bounds).as_tuple()) != session.window_bounds:
            raise VisualStaleError("the target window bounds changed since capture; locate again")
        point = mark.center
        try:
            result = self.executor.click(
                point, hwnd=session.window_hwnd, pid=session.window_pid,
                window_bounds=session.window_bounds,
            )
        except VisualStaleError:
            raise
        except (VisualPolicyError, VisualExecutorError) as exc:
            raise VisualPolicyError(str(exc)[:200]) from exc
        out = {"ok": True, "mark_id": mark.mark_id, "point": list(point),
               "coordinate_space": "global_physical_px"}
        if isinstance(result, dict):
            out.update({k: v for k, v in result.items() if k != "point"})
        # The capture is consumed by one click; a later action must re-locate.
        with self._lock:
            self._sessions.pop(str(window_id), None)
        return out

    def type_text(
        self,
        *,
        window_id: str,
        mark_id: str,
        expected_revision: int,
        text: str,
        window_key: str,
        window_bounds: Any,
        now: float | None = None,
    ) -> dict:
        """Focus one visual mark with a click, then type Unicode text into it."""
        if self.executor is None or not self.executor.available():
            raise VisualUnavailableError("no visual click executor is available")
        if not callable(getattr(self.executor, "type_text", None)):
            raise VisualUnavailableError("the visual executor does not support typing")
        if not isinstance(text, str) or not text or len(text) > 200:
            raise ValueError("text must be 1..200 characters")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise ValueError("text must not contain control characters")
        session, mark = self.validate_target(
            window_id=window_id, mark_id=mark_id, expected_revision=expected_revision, now=now
        )
        if mark.sensitive:
            raise VisualPolicyError("sensitive visual targets cannot be typed into")
        if str(window_key) != session.window_key:
            raise VisualStaleError("the target window identity changed since capture; locate again")
        if tuple(Bounds.from_tuple(window_bounds).as_tuple()) != session.window_bounds:
            raise VisualStaleError("the target window bounds changed since capture; locate again")
        point = mark.center
        try:
            click_result = self.executor.click(
                point, hwnd=session.window_hwnd, pid=session.window_pid,
                window_bounds=session.window_bounds,
            )
            self.sleep(0.08)
            typed = self.executor.type_text(
                text, hwnd=session.window_hwnd, pid=session.window_pid,
                window_bounds=session.window_bounds,
            )
        except VisualStaleError:
            raise
        except (VisualPolicyError, VisualExecutorError) as exc:
            raise VisualPolicyError(str(exc)[:200]) from exc
        out = {"ok": True, "mark_id": mark.mark_id, "point": list(point),
               "typed_length": len(text), "coordinate_space": "global_physical_px"}
        if isinstance(click_result, dict) and "backend" in click_result:
            out["click_backend"] = click_result["backend"]
        if isinstance(typed, dict):
            out.update({k: v for k, v in typed.items() if k not in ("point", "text")})
        with self._lock:
            self._sessions.pop(str(window_id), None)
        return out

    # ---------------------------------------------------------------- verify
    def verify_text(
        self,
        *,
        window_bounds: Any,
        expected_text: str,
        authorized: bool = False,
        settle_s: float = 0.25,
    ) -> dict:
        if authorized is not True:
            raise CaptureDenied("visual verification requires explicit user authorization")
        if not self.available():
            raise VisualUnavailableError("local OCR or screen capture is not available")
        expected = str(expected_text or "").strip()
        if not expected or len(expected) > 120:
            raise ValueError("expected_text must be a short non-empty string")
        b = Bounds.from_tuple(window_bounds)
        if settle_s > 0:
            self.sleep(float(settle_s))
        cap = self.capture.capture_region(b.as_tuple(), authorized=True)
        lines = self.ocr.recognize(cap.image, origin=(b.x, b.y))
        matched = next(
            (line for line in lines if (not line.sensitive) and expected.casefold() in line.text.casefold()),
            None,
        )
        return {
            "status": "satisfied" if matched is not None else "unsatisfied",
            "source": "visual_ocr",
            "expected": expected[:80],
            "matched_text": matched.text[:80] if matched is not None else None,
            "line_count": len(lines),
            "capture_sha256": cap.metadata.sha256[:16],
        }

    def render_overlay(self, *, window_id: str, mark_ids: Iterable[str] | None = None) -> Any | None:
        """Render the latest Set-of-Marks overlay in memory for diagnostics/UI.

        Never persisted here; returns None when there is no fresh session.
        """
        with self._lock:
            session = self._sessions.get(str(window_id))
            if session is None or self.capture is None:
                return None
            marks = list(session.marks)
            if mark_ids is not None:
                wanted = set(mark_ids)
                marks = [m for m in marks if m.mark_id in wanted]
            if not marks:
                return None
            bounds = session.window_bounds
            now_s = self.clock()
            if now_s - (session.captured_at_ms / 1000.0) > self.ttl_s:
                return None
        cap = self.capture.capture_region(bounds, authorized=True)
        return render_marks(cap.image, marks, origin=(bounds[0], bounds[1]))


__all__ = [
    "VisualCaptureSession",
    "VisualFallback",
    "VisualUnavailableError",
]
