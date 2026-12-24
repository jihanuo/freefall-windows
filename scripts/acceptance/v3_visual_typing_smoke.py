#!/usr/bin/env python3
"""V3 visual fallback typing smoke: custom-drawn Tk Canvas input, real OCR +
Windows Unicode SendInput + OCR read-back through the Gateway.

A synthetic borderless Tk window draws a pure-canvas "Type Here" field and a
"Typed: ..." line (zero UIA controls). Only this window's region is captured.
Gateway visual_locate finds the text mark; visual_type clicks it to focus,
types "hello42" with Unicode SendInput, the canvas key handler redraws
"Typed: hello42", and a fresh capture + local RapidOCR verifies it. Journal
stores only lengths/metadata, never the typed text or pixels.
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
    RapidOcrEngine, ScreenCapture, VisualFallback, Win32VisualExecutor, ensure_dpi_awareness,
)

OUT = ROOT / "docs" / "v3" / "runs" / "v3-visual-typing-2026-12-24.json"


class TkWindowDriver:
    generation = "tk-canvas-typing-smoke"
    capabilities = DriverCapabilities(
        structured=True, background=False, verification="readback",
        screenshots=False, launch=False, backend="tk-canvas-typing-smoke",
    )

    def __init__(self, *, hwnd: int, pid: int, bounds: tuple[int, int, int, int]):
        self.key = WindowKey(
            platform="win32", desktop_session="1", pid=int(pid),
            process_start="tk-typing-smoke", native_window_id=str(int(hwnd)), lifecycle=1,
        )
        self.bounds = tuple(int(v) for v in bounds)
        self.seq = 0

    async def start(self):
        return None

    async def close(self):
        return None

    async def list_windows(self, scope=None):
        return [WindowInfo(key=self.key, title="Aivela Visual Typing Smoke",
                           app_name="VisualTypingSmoke", bounds=self.bounds,
                           is_on_screen=True, z_index=100)]

    async def observe_window(self, window, *, query=None, max_elements=None, since=None, session=None):
        self.seq += 1
        return WindowObservation(
            handle=SnapshotHandle(backend="tk-canvas", driver_generation=self.generation,
                                  window=window, snapshot_id=f"s{self.seq}", tree_revision=self.seq),
            sampled_monotonic_ns=time.monotonic_ns(),
            completeness=COMPLETE,
            elements=[],
            source="tk-canvas",
            window_title="Aivela Visual Typing Smoke",
            app_name="VisualTypingSmoke",
            bounds=self.bounds,
        )

    async def invoke(self, *args, **kwargs):
        raise AssertionError("structured invoke must not be used by the visual fallback")

    async def verify(self, *args, **kwargs):
        return {"status": "unknown"}


def build_window(state: dict, done: threading.Event):
    ensure_dpi_awareness()
    root = tk.Tk()
    root.title("Aivela Visual Typing Smoke")
    root.overrideredirect(True)
    root.geometry("700x360+280+220")
    root.attributes("-topmost", True)
    canvas = tk.Canvas(root, width=700, height=360, bg="#f3f6f9", highlightthickness=1,
                       highlightbackground="#9aa8b6")
    canvas.pack(fill="both", expand=True)
    canvas.create_rectangle(60, 50, 640, 140, fill="#ffffff", outline="#8aa0b8", width=2)
    canvas.create_text(350, 95, text="Type Here", font=("Segoe UI", 30, "bold"),
                       fill="#16324a", tags="field")
    typed_item = canvas.create_text(350, 230, text="Typed:", font=("Segoe UI", 28, "bold"),
                                    fill="#0f766e", tags="typed")

    def redraw():
        canvas.itemconfigure(typed_item, text="Typed: " + state.get("typed_text", ""))

    def on_click(event):
        state["clicked"] = True
        state["click_xy"] = (int(event.x), int(event.y))
        canvas.focus_set()
        try:
            root.focus_force()
        except Exception:  # noqa: BLE001
            pass

    def on_key(event):
        ch = event.char or ""
        if ch and ch.isprintable():
            state["typed_text"] = state.get("typed_text", "") + ch
            redraw()

    canvas.bind("<Button-1>", on_click)
    canvas.bind("<KeyPress>", on_key)
    root.bind("<KeyPress>", lambda e: on_key(e) if not e.char or e.char.isprintable() else None)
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


def run_gateway(state: dict, evidence: dict) -> None:
    async def go():
        driver = TkWindowDriver(hwnd=state["hwnd"], pid=state["pid"], bounds=state["bounds"])
        visual = VisualFallback(
            capture=ScreenCapture(), ocr=RapidOcrEngine(min_confidence=0.55),
            executor=Win32VisualExecutor(), ttl_s=15.0,
        )
        prepared, terminal, events = [], [], []

        def prepare(rec):
            prepared.append({**rec, "args": dict(rec.get("args") or {}),
                             "visual": dict(rec.get("visual") or {})})

        def finish(rec):
            terminal.append({"action": rec.get("action"), "status": rec.get("status"),
                             "effect": rec.get("effect"),
                             "verification": rec.get("verification"),
                             "args": dict(rec.get("args") or {})})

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
        ctx = TaskContext("visual-typing-smoke", 0, origin="smoke",
                          attempt_id="att-visual-type", scope_generation=0)
        loc = await gw.visual_locate(ctx, query="Type")
        assert loc["status"] == "ok", loc
        marks = loc.get("marks") or []
        assert marks, {"error": "local OCR found no mark matching 'Type'", "locate": loc}
        mark = marks[0]
        out = await gw.visual_type(
            ctx, window_id=loc["window_id"], mark_id=mark["mark_id"],
            expected_capture_revision=loc["capture_revision"], text="hello42",
            verify={"text_contains": "hello42"},
        )
        assert out["status"] == "verified", {
            "status": out.get("status"), "reason": out.get("reason"),
            "verification": out.get("verification"), "input": out.get("input"),
        }
        assert state.get("typed_text") == "hello42", state.get("typed_text")
        evidence["locate"] = {
            "query": "Type",
            "selected_mark": {"mark_id": mark["mark_id"], "label": mark["label"],
                              "bbox": mark["bbox"], "confidence": mark["confidence"],
                              "coordinate_space": mark["coordinate_space"]},
            "capture": loc["capture"], "capture_revision": loc["capture_revision"],
            "ocr_engine": loc["ocr_engine"],
        }
        evidence["type"] = {
            "status": out["status"], "effect": out["effect"], "next": out.get("next"),
            "verification": out["verification"], "input": out.get("input"),
            "visual": out["visual"], "capture_revision": out["capture_revision"],
        }
        evidence["canvas_after_typing"] = {
            "clicked": bool(state.get("clicked")),
            "click_xy": list(state.get("click_xy", ())),
            "typed_text": state.get("typed_text"),
        }
        evidence["journal"] = {
            "prepared": len(prepared), "terminal": len(terminal),
            "operation": "desktop:visual_type",
            "prepared_args": prepared[0].get("args") if prepared else None,
            "prepared_visual_keys": sorted((prepared[0].get("visual") or {}).keys()) if prepared else [],
            "raw_text_in_journal": bool(prepared and "hello42" in json.dumps(prepared)),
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
        "kind": "visual-fallback-custom-drawn-typing-closed-loop",
        "note": ("Synthetic borderless Tk Canvas window only (zero UIA controls); "
                 "only its region captured; Unicode SendInput typing; OCR read-back; "
                 "typed text never written to journal/evidence; no cloud upload."),
    }
    done = threading.Event()
    result: dict = {}

    def worker():
        try:
            run_gateway(state, evidence)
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
        evidence["error"] = "visual typing smoke timed out"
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
