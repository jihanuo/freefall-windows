#!/usr/bin/env python3
"""V3 Phase 1 WB-C smoke: real text-bearing custom-drawn visual fallback loop.

Creates its own synthetic borderless Tkinter Canvas window (pure custom-drawn
widgets: canvas background + text items, zero UIA controls), then drives the
real path through the Gateway:

  authorized region capture (PIL/ImageGrab, only this synthetic window's
  bounds) -> real local RapidOCR (PP-OCRv4 ONNX, no cloud) -> Set-of-Marks ->
  Gateway write gate + journal + dispatch fence -> real Win32 click at the
  OCR mark center -> Tk canvas changes its drawn status text -> fresh capture
  + OCR read-back verification.

No other window is captured, read, or clicked; no raw screenshot is written
to the repository; evidence holds metadata only. The OmniParser v3 icon
detector is not installed yet, so icon-only/no-text controls are out of scope.
"""
from __future__ import annotations

import asyncio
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

OUT = ROOT / "docs" / "v3" / "runs" / "v3-visual-fallback-2026-12-24.json"


class TkWindowDriver:
    """Reports the synthetic Canvas window as one structured window with zero
    UIA controls, so only the visual fallback can locate the drawn text."""

    generation = "tk-canvas-visual-smoke"
    capabilities = DriverCapabilities(
        structured=True, background=False, verification="readback",
        screenshots=False, launch=False, backend="tk-canvas-smoke",
    )

    def __init__(self, *, hwnd: int, pid: int, bounds: tuple[int, int, int, int]):
        self.key = WindowKey(
            platform="win32", desktop_session="1", pid=int(pid),
            process_start="tk-canvas-smoke", native_window_id=str(int(hwnd)), lifecycle=1,
        )
        self.bounds = tuple(int(v) for v in bounds)
        self.seq = 0

    async def start(self):
        return None

    async def close(self):
        return None

    async def list_windows(self, scope=None):
        return [WindowInfo(key=self.key, title="Aivela Visual Canvas Smoke",
                           app_name="VisualCanvasSmoke", bounds=self.bounds,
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
            window_title="Aivela Visual Canvas Smoke",
            app_name="VisualCanvasSmoke",
            bounds=self.bounds,
        )

    async def invoke(self, *args, **kwargs):
        raise AssertionError("structured invoke must not be used by the visual fallback")

    async def verify(self, *args, **kwargs):
        return {"status": "unknown"}


def build_window(state: dict, done: threading.Event):
    """Create the synthetic custom-drawn window on the main (Tk) thread."""
    ensure_dpi_awareness()
    root = tk.Tk()
    root.title("Aivela Visual Canvas Smoke")
    root.overrideredirect(True)
    root.geometry("700x380+260+200")
    root.attributes("-topmost", True)
    canvas = tk.Canvas(root, width=700, height=380, bg="#f2f5f8", highlightthickness=1,
                       highlightbackground="#9aa8b6")
    canvas.pack(fill="both", expand=True)
    canvas.create_rectangle(40, 40, 660, 140, fill="#ffffff", outline="#9aa8b6", width=2)
    canvas.create_text(350, 90, text="Aivela Visual Canvas", font=("Segoe UI", 30, "bold"),
                       fill="#16324a", tags="heading")
    canvas.create_rectangle(190, 180, 510, 270, fill="#2dd4bf", outline="#0f766e", width=3)
    canvas.create_text(350, 225, text="Start Calc", font=("Segoe UI", 30, "bold"),
                       fill="#062b2b", tags="button")
    status_item = canvas.create_text(350, 325, text="Status: Waiting", font=("Segoe UI", 24),
                                     fill="#26364a", tags="status")

    def on_click(event):
        state["clicked"] = True
        state["click_xy"] = (int(event.x), int(event.y))
        canvas.itemconfigure(status_item, text="Status: Done 42")
        state["status_text"] = "Status: Done 42"

    canvas.bind("<Button-1>", on_click)
    root.update_idletasks()
    root.update()
    import ctypes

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
        elif time.monotonic() - started > 35:
            state["timeout"] = True
            done.set()
            root.after(50, root.destroy)
        else:
            root.after(100, poll_done)

    root.after(100, poll_done)
    return root


def run_gateway(state: dict, evidence: dict, done: threading.Event) -> None:
    async def go():
        driver = TkWindowDriver(hwnd=state["hwnd"], pid=state["pid"], bounds=state["bounds"])
        ocr = RapidOcrEngine(min_confidence=0.55)
        visual = VisualFallback(
            capture=ScreenCapture(), ocr=ocr, executor=Win32VisualExecutor(), ttl_s=15.0,
        )
        prepared, terminal, events = [], [], []

        def prepare(rec):
            prepared.append({**rec, "args": dict(rec.get("args") or {}),
                             "visual": dict(rec.get("visual") or {})})

        def finish(rec):
            terminal.append({"action": rec.get("action"), "status": rec.get("status"),
                             "effect": rec.get("effect"),
                             "verification": rec.get("verification"),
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
        ctx = TaskContext("visual-smoke", 0, origin="smoke", attempt_id="att-visual", scope_generation=0)
        loc = await gw.visual_locate(ctx, query="Start")
        assert loc["status"] == "ok", loc
        marks = loc.get("marks") or []
        assert marks, {"error": "local OCR found no mark matching 'Start'", "locate": loc}
        mark = marks[0]
        out = await gw.visual_act(
            ctx,
            window_id=loc["window_id"],
            mark_id=mark["mark_id"],
            expected_capture_revision=loc["capture_revision"],
            verify={"text_contains": "Done 42"},
        )
        assert out["status"] == "verified", {
            "status": out.get("status"), "reason": out.get("reason"),
            "verification": out.get("verification"), "click": out.get("click"),
            "visual": out.get("visual"),
        }
        assert state.get("clicked") is True, "the canvas click handler did not run"
        assert state.get("status_text") == "Status: Done 42"
        evidence["locate"] = {
            "query": "Start",
            "marks": [m["mark_id"] for m in marks],
            "selected_mark": {
                "mark_id": mark["mark_id"], "label": mark["label"],
                "bbox": mark["bbox"], "confidence": mark["confidence"],
                "coordinate_space": mark["coordinate_space"], "kind": mark["kind"],
                "sensitive": mark["sensitive"],
            },
            "capture": loc["capture"],
            "capture_revision": loc["capture_revision"],
            "ocr_engine": loc["ocr_engine"],
            "structured_count": loc["structured_count"],
            "visual_only_count": loc["visual_only_count"],
            "omniparser_v3": loc["omniparser_v3"],
        }
        evidence["act"] = {
            "status": out["status"], "effect": out["effect"], "next": out.get("next"),
            "verification": out["verification"],
            "click": out.get("click"),
            "visual": out["visual"],
            "capture_revision": out["capture_revision"],
        }
        evidence["canvas_after_click"] = {
            "clicked": bool(state.get("clicked")), "click_xy": list(state.get("click_xy", ())),
            "status_text": state.get("status_text"),
        }
        evidence["journal"] = {
            "prepared": len(prepared), "terminal": len(terminal),
            "operation": "desktop:visual_click",
            "prepared_visual_keys": sorted((prepared[0].get("visual") or {}).keys()) if prepared else [],
            "prepared_has_label_or_image": bool(prepared and (
                "label" in (prepared[0].get("visual") or {})
                or "image" in json.dumps(prepared[0])
            )),
            "terminal_status": terminal[-1]["status"] if terminal else None,
            "verification_source": (terminal[-1]["verification"] or {}).get("source") if terminal else None,
        }
        evidence["presentation"] = {
            "kinds": [e["kind"] for e in events if str(e.get("kind", "")).startswith("action.")],
            "attempt_ids": sorted({e.get("attempt_id") for e in events
                                   if str(e.get("kind", "")).startswith("action.")}),
        }
        await gw.close()

    asyncio.run(go())


def main() -> int:
    state: dict = {}
    evidence: dict = {
        "date": "2026-12-24",
        "kind": "visual-fallback-custom-drawn-ocr-closed-loop",
        "ocr": local_ocr_capabilities(),
        "omniparser_v3": omniparser_v3_status(),
        "note": ("Synthetic borderless Tk Canvas window only (zero UIA controls); "
                 "only its own region is captured; raw image never saved; no cloud upload."),
    }
    done = threading.Event()
    result: dict = {}

    def worker():
        try:
            run_gateway(state, evidence, done)
            result["ok"] = True
        except Exception as exc:  # noqa: BLE001
            result["ok"] = False
            result["error"] = f"{type(exc).__name__}: {str(exc)[:800]}"
        finally:
            done.set()

    root = build_window(state, done)
    worker_thread = threading.Thread(target=worker, daemon=True)
    worker_thread.start()
    root.mainloop()
    worker_thread.join(timeout=8)
    if state.get("timeout"):
        evidence["status"] = "blocked"
        evidence["error"] = "visual fallback smoke timed out"
    elif result.get("ok"):
        evidence["status"] = "pass"
        evidence["window"] = {"bounds": list(state["bounds"]),
                              "classes": "borderless Tk Canvas (custom-drawn)",
                              "structured_controls": 0}
    else:
        evidence["status"] = "blocked"
        evidence["error"] = result.get("error", "unknown error")
    evidence["cleanup"] = {"worker_alive": worker_thread.is_alive()}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if evidence.get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
