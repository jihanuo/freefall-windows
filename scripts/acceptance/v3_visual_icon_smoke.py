#!/usr/bin/env python3
"""V3 Phase 1 WB-C smoke: icon-only custom-drawn visual fallback loop.

Creates a synthetic borderless Tkinter Canvas window (zero UIA controls) that
draws an icon-only custom shape (no text on it) and a separate custom-drawn
status text area showing "Status: Waiting". It then drives the real path
through the Gateway:

  authorized region capture (PIL/ImageGrab, only this synthetic window's
  bounds) -> real local RapidOCR (PP-OCRv4 ONNX, no cloud) + real MIT
  OmniParser v3 ``icon_detect_v3`` icon detector (TorchScript CPU, verified
  local weights) -> Set-of-Marks -> choose the icon mark (kind='icon',
  source='omniparser-icon_detect_v3') whose center is nearest/inside the known
  custom icon shape -> Gateway write gate + journal (metadata only) +
  presentation + dispatch fence -> real Win32 click at the icon mark center ->
  Tk canvas click handler changes the status text to "Status: Icon Done" ->
  fresh capture + OCR read-back verification.

If the detector finds no icon region covering the known custom icon shape on
the first attempt, the synthetic icon drawing/contrast/size is adjusted and
the loop is retried once (the model is never changed). No other window is
captured, read, or clicked; raw screenshots are never written to disk or
uploaded; journal/evidence hold metadata only.

Run with the torch-enabled acceptance venv:

  D:/aivela/.venv/Scripts/python.exe scripts/acceptance/v3_visual_icon_smoke.py
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
import pathlib
import sys
import threading
import time
import tkinter as tk

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use import ComputerUseGateway, TaskContext  # noqa: E402
from freefall.computer_use.contracts import (  # noqa: E402
    COMPLETE, DriverCapabilities, SnapshotHandle, WindowInfo, WindowKey, WindowObservation,
)
from freefall.computer_use.visual import (  # noqa: E402
    RapidOcrEngine, ScreenCapture, VisualFallback, Win32VisualExecutor,
    ensure_dpi_awareness, local_ocr_capabilities, omniparser_v3_status,
)
from freefall.computer_use.visual.icon_detector import OmniParserV3Detector  # noqa: E402

OUT = ROOT / "docs" / "v3" / "runs" / "v3-visual-icon-2026-12-24.json"
WINDOW_TITLE = "Aivela Visual Icon Smoke"
ATTEMPT_ID = "att-visual-icon"
LOCATE_TIMEOUT_S = 90.0


class DetectionMiss(RuntimeError):
    """The real detector returned no icon region covering our known shape."""


# ----------------------------------------------------------------- synthetic drawing

ICON_CENTER = (180, 170)  # canvas-local px
STATUS_TEXT = "Status: Waiting"
STATUS_TEXT_AFTER = "Status: Icon Done"

ICON_SPECS = (
    {
        "name": "attempt1-blue-tile-white-play",
        "description": "120x120 vivid blue square tile with a white play triangle glyph",
        "bg": "#f2f5f8",
        "icon_box": (120, 110, 240, 230),  # local x0,y0,x1,y1
        "center": ICON_CENTER,
        "drawing": {
            "tile": {"box": [120, 110, 240, 230], "fill": "#0f62fe", "outline": "#04278c", "width": 5},
            "glyph": {"shape": "polygon", "points": [[155, 135], [155, 205], [220, 170]], "fill": "#ffffff"},
        },
    },
    {
        "name": "attempt2-yellow-tile-black-play",
        "description": "150x150 bright yellow square tile with a black play triangle glyph (stronger contrast, larger)",
        "bg": "#ffffff",
        "icon_box": (105, 95, 255, 245),
        "center": ICON_CENTER,
        "drawing": {
            "tile": {"box": [105, 95, 255, 245], "fill": "#facc15", "outline": "#111827", "width": 6},
            "glyph": {"shape": "polygon", "points": [[142, 120], [142, 220], [232, 170]], "fill": "#111827"},
        },
    },
)


def draw_icon(canvas: tk.Canvas, spec: dict) -> None:
    tile = spec["drawing"]["tile"]
    x0, y0, x1, y1 = tile["box"]
    canvas.create_rectangle(
        x0, y0, x1, y1, fill=tile["fill"], outline=tile["outline"], width=tile["width"], tags="icon",
    )
    glyph = spec["drawing"]["glyph"]
    pts = [coord for point in glyph["points"] for coord in point]
    canvas.create_polygon(*pts, fill=glyph["fill"], outline=glyph["fill"], tags="icon")
    # Deliberately no text on or near the icon: it is an icon-only target.


class TkWindowDriver:
    """Reports the synthetic Canvas window as one structured window with zero
    UIA controls, so only the visual fallback can locate the icon shape."""

    generation = "tk-canvas-icon-smoke"
    capabilities = DriverCapabilities(
        structured=True, background=False, verification="readback",
        screenshots=False, launch=False, backend="tk-canvas-icon-smoke",
    )

    def __init__(self, *, hwnd: int, pid: int, bounds: tuple[int, int, int, int]):
        self.key = WindowKey(
            platform="win32", desktop_session="1", pid=int(pid),
            process_start="tk-canvas-icon-smoke", native_window_id=str(int(hwnd)), lifecycle=1,
        )
        self.bounds = tuple(int(v) for v in bounds)
        self.seq = 0

    async def start(self):
        return None

    async def close(self):
        return None

    async def list_windows(self, scope=None):
        return [WindowInfo(key=self.key, title=WINDOW_TITLE,
                           app_name="VisualIconSmoke", bounds=self.bounds,
                           is_on_screen=True, z_index=100)]

    async def observe_window(self, window, *, query=None, max_elements=None, since=None, session=None):
        self.seq += 1
        return WindowObservation(
            handle=SnapshotHandle(backend="tk-canvas", driver_generation=self.generation,
                                  window=window, snapshot_id=f"s{self.seq}", tree_revision=self.seq),
            sampled_monotonic_ns=time.monotonic_ns(),
            completeness=COMPLETE,
            elements=[],  # custom-drawn canvas: no structured child controls
            source="tk-canvas",
            window_title=WINDOW_TITLE,
            app_name="VisualIconSmoke",
            bounds=self.bounds,
        )

    async def invoke(self, *args, **kwargs):
        raise AssertionError("structured invoke must not be used by the visual fallback")

    async def verify(self, *args, **kwargs):
        return {"status": "unknown"}


def build_window(state: dict, done: threading.Event, spec: dict):
    """Create the synthetic custom-drawn window on the main (Tk) thread."""
    ensure_dpi_awareness()
    root = tk.Tk()
    root.title(WINDOW_TITLE)
    root.overrideredirect(True)
    root.geometry("700x380+260+200")
    root.attributes("-topmost", True)
    canvas = tk.Canvas(root, width=700, height=380, bg=spec["bg"], highlightthickness=1,
                       highlightbackground="#9aa8b6")
    canvas.pack(fill="both", expand=True)
    draw_icon(canvas, spec)
    status_item = canvas.create_text(350, 325, text=STATUS_TEXT, font=("Segoe UI", 24),
                                     fill="#26364a", tags="status")
    hit_box = tuple(int(v) for v in spec["icon_box"])

    def on_click(event):
        x, y = int(event.x), int(event.y)
        state.setdefault("clicks", []).append([x, y])
        if hit_box[0] <= x <= hit_box[2] and hit_box[1] <= y <= hit_box[3]:
            state["clicked"] = True
            state["click_xy"] = (x, y)
            canvas.itemconfigure(status_item, text=STATUS_TEXT_AFTER)
            state["status_text"] = STATUS_TEXT_AFTER
            canvas.update_idletasks()
        else:
            state["missed_clicks"] = int(state.get("missed_clicks", 0)) + 1

    canvas.bind("<Button-1>", on_click)
    root.update_idletasks()
    root.update()
    frame = str(root.wm_frame() or "")
    try:
        hwnd = int(frame, 16) if frame else int(root.winfo_id())
    except ValueError:
        hwnd = int(root.winfo_id())
    rect = (ctypes.c_long * 4)()
    ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect))
    l, t, r, btm = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
    if r - l < 32 or btm - t < 32:
        l, t = int(root.winfo_rootx()), int(root.winfo_rooty())
        r, btm = l + int(root.winfo_width()), t + int(root.winfo_height())
    state["hwnd"] = hwnd
    state["pid"] = os.getpid()
    state["bounds"] = (l, t, r - l, btm - t)
    started = time.monotonic()

    def poll_done():
        if done.is_set():
            root.after(180, root.destroy)
        elif time.monotonic() - started > LOCATE_TIMEOUT_S:
            state["timeout"] = True
            done.set()
            root.after(50, root.destroy)
        else:
            root.after(100, poll_done)

    root.after(100, poll_done)
    return root


# ----------------------------------------------------------------- gateway loop

def mark_center(mark: dict) -> tuple[float, float]:
    b = mark.get("bbox") or {}
    return (float(b.get("x", 0)) + float(b.get("w", 0)) / 2.0,
            float(b.get("y", 0)) + float(b.get("h", 0)) / 2.0)


def run_gateway(state: dict, spec: dict, attempt_ev: dict, done: threading.Event) -> None:
    async def go():
        detector = OmniParserV3Detector()
        desc = detector.describe()
        attempt_ev["detector"] = {
            "name": desc.get("name"),
            "available": desc.get("available"),
            "reason": desc.get("reason"),
            "license": desc.get("license"),
            "policy": desc.get("policy"),
            "imgsz": desc.get("imgsz"),
            "conf_threshold": desc.get("conf_threshold"),
            "iou_threshold": desc.get("iou_threshold"),
            "max_regions": desc.get("max_regions"),
            "inference": desc.get("inference"),
            "runtime": desc.get("runtime"),
            "weights": {
                k: (desc.get("weights") or {}).get(k)
                for k in ("path", "present", "size", "size_ok", "verified", "verification",
                          "license", "source", "revision")
            },
            "captioner": desc.get("captioner"),
        }
        if not desc.get("available"):
            raise RuntimeError(f"OmniParser v3 detector unavailable: {desc.get('reason')}")

        driver = TkWindowDriver(hwnd=state["hwnd"], pid=state["pid"], bounds=state["bounds"])
        ocr = RapidOcrEngine(min_confidence=0.55)
        visual = VisualFallback(
            capture=ScreenCapture(), ocr=ocr, executor=Win32VisualExecutor(),
            icon_detector=detector, ttl_s=30.0,
        )
        prepared, terminal, events = [], [], []

        def prepare(rec):
            prepared.append({**rec, "args": dict(rec.get("args") or {}),
                             "visual": dict(rec.get("visual") or {})})

        def finish(rec):
            terminal.append({"action": rec.get("action"), "status": rec.get("status"),
                             "effect": rec.get("effect"),
                             "verification": rec.get("verification"),
                             "args": dict(rec.get("args") or {}),
                             "visual": dict(rec.get("visual") or {})})

        gw = ComputerUseGateway(
            driver,
            authorize=lambda task_id, revision: True,
            authorize_write=lambda ctx: True,
            on_prepare=prepare,
            on_action=finish,
            on_presentation=events.append,
            visual=visual,
            visual_authorized=True,
        )
        await gw.start()
        try:
            ctx = TaskContext("visual-icon-smoke", 0, origin="smoke",
                              attempt_id=ATTEMPT_ID, scope_generation=0)
            t0 = time.perf_counter()
            # No text query: every OCR and icon mark is returned.
            loc = await gw.visual_locate(ctx, query=None)
            locate_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            assert loc["status"] == "ok", {
                "status": loc.get("status"), "reason": loc.get("reason"),
                "error_kind": loc.get("error_kind"),
            }
            marks = loc.get("marks") or []
            bounds = state["bounds"]
            cx_local, cy_local = spec["center"]
            expected_center = (bounds[0] + cx_local, bounds[1] + cy_local)
            hx0, hy0, hx1, hy1 = spec["icon_box"]
            hit_global = (bounds[0] + hx0, bounds[1] + hy0, bounds[0] + hx1, bounds[1] + hy1)

            icon_marks = [m for m in marks if m.get("kind") == "icon"]
            ranked = []
            for m in icon_marks:
                mx, my = mark_center(m)
                inside = (hit_global[0] - 8 <= mx <= hit_global[2] + 8
                          and hit_global[1] - 8 <= my <= hit_global[3] + 8)
                dist = ((mx - expected_center[0]) ** 2 + (my - expected_center[1]) ** 2) ** 0.5
                ranked.append({
                    "mark": m, "center": [round(mx, 1), round(my, 1)],
                    "distance_px": round(dist, 1), "inside_icon_shape": bool(inside),
                })
            ranked.sort(key=lambda r: (0 if r["inside_icon_shape"] else 1, r["distance_px"]))
            selection = {
                "query": None,
                "window_id": loc["window_id"],
                "expected_icon_center_global": [expected_center[0], expected_center[1]],
                "icon_hit_box_global": list(hit_global),
                "marks": [
                    {
                        "mark_id": m["mark_id"], "region_id": m.get("region_id"),
                        "label": m.get("label"), "kind": m.get("kind"),
                        "source": m.get("source"), "bbox": m.get("bbox"),
                        "confidence": m.get("confidence"),
                        "coordinate_space": m.get("coordinate_space"),
                        "sensitive": m.get("sensitive"),
                        "capture_revision": m.get("capture_revision"),
                    }
                    for m in marks
                ],
                "mark_count": len(marks),
                "icon_mark_count": len(icon_marks),
                "icon_candidates": [
                    {
                        "mark_id": r["mark"]["mark_id"],
                        "kind": r["mark"].get("kind"),
                        "source": r["mark"].get("source"),
                        "bbox": r["mark"].get("bbox"),
                        "confidence": r["mark"].get("confidence"),
                        "center": r["center"],
                        "distance_px": r["distance_px"],
                        "inside_icon_shape": r["inside_icon_shape"],
                    }
                    for r in ranked
                ],
                "selected_mark": None,
                "capture": loc["capture"],
                "capture_revision": loc["capture_revision"],
                "ocr_engine": loc["ocr_engine"],
                "structured_count": loc["structured_count"],
                "visual_only_count": loc["visual_only_count"],
                "omniparser_v3": loc["omniparser_v3"],
                "locate_elapsed_ms": locate_ms,
            }
            attempt_ev["locate"] = selection
            if not ranked:
                raise DetectionMiss(
                    f"OmniParser v3 returned {len(icon_marks)} icon marks (marks={len(marks)}) "
                    f"for synthetic icon spec '{spec['name']}'"
                )
            best = ranked[0]
            if not best["inside_icon_shape"]:
                raise DetectionMiss(
                    "nearest OmniParser v3 icon mark center is outside the known custom icon shape "
                    f"(distance {best['distance_px']}px, spec '{spec['name']}')"
                )
            mark = best["mark"]
            assert mark["kind"] == "icon", mark
            assert mark["source"] == "omniparser-icon_detect_v3", mark
            selected = {
                "mark_id": mark["mark_id"], "region_id": mark.get("region_id"),
                "label": mark["label"], "bbox": mark["bbox"],
                "confidence": mark["confidence"],
                "coordinate_space": mark["coordinate_space"],
                "kind": mark["kind"], "source": mark["source"],
                "sensitive": mark["sensitive"],
                "center": best["center"], "distance_px": best["distance_px"],
                "inside_icon_shape": best["inside_icon_shape"],
            }
            selection["selected_mark"] = selected

            t1 = time.perf_counter()
            out = await gw.visual_act(
                ctx,
                window_id=loc["window_id"],
                mark_id=mark["mark_id"],
                expected_capture_revision=loc["capture_revision"],
                verify={"text_contains": "Icon Done"},
            )
            act_ms = round((time.perf_counter() - t1) * 1000.0, 1)
            attempt_ev["act"] = {
                "status": out["status"], "effect": out["effect"], "next": out.get("next"),
                "verification": out["verification"],
                "click": out.get("click"),
                "visual": out["visual"],
                "capture_revision": out["capture_revision"],
                "act_elapsed_ms": act_ms,
            }
            attempt_ev["canvas_after_click"] = {
                "clicked": bool(state.get("clicked")),
                "click_xy": list(state.get("click_xy", ())),
                "status_text": state.get("status_text"),
                "clicks_received": list(state.get("clicks") or []),
                "missed_clicks": int(state.get("missed_clicks", 0)),
            }
            assert out["status"] == "verified", {
                "status": out.get("status"), "reason": out.get("reason"),
                "verification": out.get("verification"), "click": out.get("click"),
                "visual": out.get("visual"),
            }
            assert out.get("effect") == "confirmed", out.get("effect")
            assert state.get("clicked") is True, "the canvas icon click handler did not run"
            assert state.get("status_text") == STATUS_TEXT_AFTER
            assert not state.get("missed_clicks"), state.get("missed_clicks")

            session_after = visual.latest_session(loc["window_id"])
            assert session_after is None, "visual capture session was not consumed by the click"
            journal_visual = prepared[0].get("visual") if prepared else {}
            prepared_blob = json.dumps(prepared, ensure_ascii=False)
            expected_visual_keys = sorted([
                "bbox", "capture_revision", "confidence", "coordinate_space",
                "label_length", "mark_id", "mark_kind", "mark_source",
                "sensitive", "window_bounds",
            ])
            journal = {
                "prepared": len(prepared),
                "terminal": len(terminal),
                "operation": "desktop:visual_click",
                "prepared_args": prepared[0].get("args") if prepared else None,
                "prepared_visual_keys": sorted(journal_visual.keys()),
                "prepared_has_label_or_image": bool(
                    "label" in journal_visual
                    or "image" in prepared_blob.lower()
                    or "base64" in prepared_blob.lower()
                    or "data:image" in prepared_blob.lower()
                ),
                "prepared_contains_status_or_done_text": bool(
                    "Status:" in prepared_blob or "Icon Done" in prepared_blob
                ),
                "raw_text_in_journal": bool(
                    "Status:" in prepared_blob or "Icon Done" in prepared_blob
                ),
                "terminal_status": terminal[-1]["status"] if terminal else None,
                "verification_source": (
                    (terminal[-1]["verification"] or {}).get("source") if terminal else None
                ),
            }
            assert journal["prepared"] == 1, journal
            assert journal["terminal"] == 1, journal
            assert journal["prepared_visual_keys"] == expected_visual_keys, journal
            assert journal["prepared_has_label_or_image"] is False, journal
            assert journal["prepared_contains_status_or_done_text"] is False, journal
            assert journal["raw_text_in_journal"] is False, journal
            assert journal["terminal_status"] == "verified", journal
            assert journal["verification_source"] == "visual_ocr", journal
            attempt_ev["journal"] = journal

            action_events = [e for e in events if str(e.get("kind", "")).startswith("action.")]
            presentation = {
                "kinds": [e["kind"] for e in action_events],
                "attempt_ids": sorted({e.get("attempt_id") for e in action_events}),
            }
            assert "action.started" in presentation["kinds"], presentation
            assert "action.result" in presentation["kinds"], presentation
            assert presentation["attempt_ids"] == [ATTEMPT_ID], presentation
            attempt_ev["presentation"] = presentation
            attempt_ev["session"] = {
                "capture_revision": loc["capture_revision"],
                "consumed_after_click": session_after is None,
            }
        finally:
            await gw.close()

    asyncio.run(go())


# ----------------------------------------------------------------- cleanup probes

def visible_top_level_windows_for_pid(pid: int) -> list[int]:
    user32 = ctypes.windll.user32
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    user32.GetWindowThreadProcessId.restype = ctypes.c_ulong
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_bool
    wndenumproc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    found: list[int] = []

    def _cb(hwnd, _lparam):
        p = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if int(p.value) == int(pid) and user32.IsWindowVisible(hwnd):
            found.append(int(hwnd))
        return True

    user32.EnumWindows(wndenumproc(_cb), 0)
    return found


def main() -> int:
    state: dict = {}
    evidence: dict = {
        "date": "2026-12-24",
        "kind": "visual-fallback-custom-drawn-icon-only-closed-loop",
        "script": str(pathlib.Path(__file__).resolve().relative_to(ROOT)).replace("\\", "/"),
        "ocr": local_ocr_capabilities(),
        "omniparser_v3": omniparser_v3_status(),
        "note": ("Synthetic borderless Tk Canvas window only (zero UIA controls); "
                 "icon-only custom-drawn target has no text; only this window's region is "
                 "captured; real MIT OmniParser icon_detect_v3 TorchScript CPU + local "
                 "RapidOCR; raw screenshots are never saved; no cloud upload."),
        "limits": [
            "Florence-2 icon_caption is not installed, so icon labels are the generic 'icon' and matching uses the known synthetic icon center/box",
            "The synthetic icon shape is authored for this smoke; real-world icon recall/precision is not measured here",
            "CPU-only TorchScript inference on synthetic canvas content; timings are for this machine",
            "Temporary retry (max once) changes only the synthetic drawing/contrast/size, never the model weights",
        ],
        "attempts": [],
    }
    done = threading.Event()
    specs = list(ICON_SPECS)
    final: dict | None = None
    overall_ok = False
    final_error = None
    last_worker_thread: threading.Thread | None = None

    for index, spec in enumerate(specs, start=1):
        state = {"attempt": index}
        attempt_ev: dict = {
            "attempt": index,
            "icon_spec": spec["name"],
            "icon_description": spec["description"],
            "icon_box_local": list(spec["icon_box"]),
            "icon_center_local": list(spec["center"]),
            "drawing": spec["drawing"],
        }
        evidence["attempts"].append(attempt_ev)
        result: dict = {}
        done = threading.Event()

        def worker():
            try:
                run_gateway(state, spec, attempt_ev, done)
                result["ok"] = True
            except DetectionMiss as exc:
                result["ok"] = False
                result["retryable"] = True
                result["error"] = f"DetectionMiss: {str(exc)[:800]}"
            except Exception as exc:  # noqa: BLE001
                result["ok"] = False
                result["error"] = f"{type(exc).__name__}: {str(exc)[:800]}"
            finally:
                done.set()

        root = build_window(state, done, spec)
        worker_thread = threading.Thread(target=worker, name=f"visual-icon-worker-{index}", daemon=True)
        last_worker_thread = worker_thread
        worker_thread.start()
        root.mainloop()
        worker_thread.join(timeout=10)
        attempt_ev["cleanup"] = {
            "worker_alive": worker_thread.is_alive(),
            "tk_mainloop_returned": True,
        }
        if state.get("timeout"):
            attempt_ev["status"] = "blocked"
            attempt_ev["error"] = f"visual icon smoke timed out after {LOCATE_TIMEOUT_S}s"
            final_error = attempt_ev["error"]
            break
        if result.get("ok"):
            attempt_ev["status"] = "pass"
            overall_ok = True
            final = attempt_ev
            break
        attempt_ev["status"] = "blocked"
        attempt_ev["error"] = result.get("error", "unknown error")
        attempt_ev["retryable"] = bool(result.get("retryable"))
        final_error = attempt_ev["error"]
        if index < len(specs) and result.get("retryable"):
            attempt_ev["retry_decision"] = "retry with adjusted synthetic icon drawing (model unchanged)"
            continue
        final = attempt_ev
        break

    evidence["status"] = "pass" if overall_ok else "blocked"
    evidence["retry_used"] = len(evidence["attempts"]) > 1
    if final_error and not overall_ok:
        evidence["error"] = final_error
    if final is not None and overall_ok:
        for key in ("detector", "locate", "act", "canvas_after_click", "journal",
                    "presentation", "session"):
            if key in final:
                evidence[key] = final[key]
        evidence["window"] = {
            "title": WINDOW_TITLE,
            "bounds": list(state["bounds"]),
            "classes": "borderless Tk Canvas (custom-drawn)",
            "structured_controls": 0,
            "icon_only_target_has_text": False,
        }

    time.sleep(0.15)
    worker_alive = bool(last_worker_thread is not None and last_worker_thread.is_alive())
    lingering_nondaemon = [
        t.name for t in threading.enumerate()
        if t is not threading.main_thread() and t.is_alive() and not t.daemon
    ]
    try:
        visible_windows = visible_top_level_windows_for_pid(os.getpid())
    except Exception as exc:  # noqa: BLE001
        visible_windows = None
        evidence["cleanup_probe_error"] = f"{type(exc).__name__}: {exc}"
    evidence["cleanup"] = {
        "worker_alive": worker_alive,
        "non_daemon_worker_threads_alive": lingering_nondaemon,
        "visible_top_level_windows_for_pid_after_close": visible_windows,
        "tk_created_and_mainlooped_on_main_thread": True,
        "async_worker_was_daemon_thread": True,
        "child_processes_spawned": 0,
    }
    if overall_ok:
        assert not worker_alive, "visual worker thread still alive after cleanup"
        assert not lingering_nondaemon, lingering_nondaemon
        assert visible_windows == [], {"visible_windows": visible_windows}

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if evidence.get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
