#!/usr/bin/env python3
"""V3 Phase 1 WB-1 smoke: Office adapters through the real Gateway path.

Uses *isolated hidden* Excel/Word DispatchEx instances (never attaches to or
closes any user document), synthetic data only, and exercises the closed
office tool surface end to end:

  office_read -> write gate -> on_prepare journal -> dispatch -> adapter
  read-back verification -> save/save_as one-time confirmation -> ContextProjection
  deictic reference resolution -> stale revision refusal.

Writes JSON evidence to docs/v3/runs/v3-office-gateway-2026-12-24.json and
quits only the instances it created.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use.context import ContextProjection  # noqa: E402
from freefall.computer_use.drivers.office import (  # noqa: E402
    ExcelComAdapter, WordComAdapter, office_com_available,
)
from freefall.computer_use.gateway import ComputerUseGateway, TaskContext  # noqa: E402

OUT = ROOT / "docs" / "v3" / "runs" / "v3-office-gateway-2026-12-24.json"


class StubDriver:
    """The Office tools do not touch the window driver; this only satisfies
    the gateway lifecycle (start/close/generation)."""

    generation = "office-gateway-smoke-stub"

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass


def office_pids(names=("EXCEL.EXE", "WINWORD.EXE")) -> set[int]:
    pids: set[int] = set()
    for name in names:
        try:
            raw = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
                                 capture_output=True, timeout=10).stdout
            text = raw.decode("gbk", errors="replace")
            for line in text.splitlines():
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) > 1 and parts[0].lower() == name.lower():
                    try:
                        pids.add(int(parts[1]))
                    except ValueError:
                        pass
        except Exception:  # noqa: BLE001
            pass
    return pids


def terminate_new(before: set[int], after: set[int]) -> list[int]:
    killed = []
    for pid in sorted(after - before):
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=10)
            killed.append(pid)
        except Exception:  # noqa: BLE001
            pass
    return killed


class Harness:
    def __init__(self, adapter):
        self.adapter = adapter
        self.prepared: list[dict] = []
        self.terminal: list[dict] = []
        self.presentation: list[dict] = []
        self.confirmations: list[dict] = []
        self.reverse_approve = False
        self.context = ContextProjection(ttl_ms=4000)
        self.gw = ComputerUseGateway(
            StubDriver(),
            authorize=lambda task_id, revision: True,
            authorize_write=lambda ctx: True,
            on_prepare=self._prepare,
            on_action=self._terminal,
            on_presentation=self.presentation.append,
            request_confirmation=self._confirm,
            office_adapters={adapter_app(adapter): adapter},
            context=self.context,
        )

    def _prepare(self, record: dict) -> None:
        self.prepared.append({**record, "args": dict(record.get("args") or {})})

    def _terminal(self, record: dict) -> None:
        self.terminal.append({
            "action_id": record.get("action_id"), "action": record.get("action"),
            "status": record.get("status"), "effect": record.get("effect"),
            "verification": record.get("verification"), "reason": record.get("reason"),
            "args": dict(record.get("args") or {}),
        })

    async def _confirm(self, request: dict) -> bool:
        self.confirmations.append(dict(request))
        return not self.reverse_approve


def adapter_app(adapter) -> str:
    return "excel" if isinstance(adapter, ExcelComAdapter) else "word"


def make_ctx() -> TaskContext:
    return TaskContext("smoke-office", 1, origin="smoke", attempt_id="att-smoke", scope_generation=0)


async def run_excel(tmp: pathlib.Path, evidence: dict) -> None:
    before = office_pids()
    adapter = None
    try:
        import win32com.client

        def factory():
            app = win32com.client.DispatchEx("Excel.Application")
            app.Visible = False
            app.DisplayAlerts = False
            app.Workbooks.Add()
            return app

        adapter = ExcelComAdapter(app_factory=factory, owned_app=True, timeout=30.0)
        h = Harness(adapter)
        await h.gw.start()
        ctx = make_ctx()

        summary = await h.gw.office_read(ctx, app="excel", op="summary")
        steps = []
        for address, values, rev in (
            ("B2", [[12000]], 0), ("B3", [[15000]], 1), ("B4", [[18000]], 2),
            ("B5", [["=SUM(B2:B3)"]], 3),
        ):
            res = await h.gw.office_act(
                ctx, app="excel", op="write_range",
                args={"sheet": "Sheet1", "address": address, "values": values,
                      "formulas": address == "B5"},
                expected_revision=rev,
            )
            assert res["status"] == "verified", res
            steps.append({"op": "write_range", "address": address, "status": res["status"],
                          "revision": res["state_revision"]})
        read1 = await h.gw.office_read(ctx, app="excel", op="read_range",
                                       args={"sheet": "Sheet1", "address": "B5"})
        assert read1["status"] == "ok" and read1["values"][0][0] == 27000, read1
        resolved = h.context.resolve("这个公式")
        w2 = await h.gw.office_act(
            ctx, app="excel", op="write_range",
            args={"sheet": "Sheet1", "address": "B5", "values": [["=SUM(B2:B4)"]], "formulas": True},
            expected_revision=4,
        )
        assert w2["status"] == "verified" and w2["state_revision"] == 5, w2
        read2 = await h.gw.office_read(ctx, app="excel", op="read_range",
                                       args={"sheet": "Sheet1", "address": "B5"})
        assert read2["values"][0][0] == 45000, read2
        out = tmp / "v3-excel-gateway-smoke.xlsx"
        saved = await h.gw.office_act(ctx, app="excel", op="save_as",
                                      args={"path": str(out)}, expected_revision=5)
        assert saved["status"] == "verified" and saved["office"]["saved"] is True, saved
        # Stale revision is refused by the adapter and never mutates the sheet.
        stale = await h.gw.office_act(
            ctx, app="excel", op="write_range",
            args={"sheet": "Sheet1", "address": "B5", "values": [[1]], "formulas": False},
            expected_revision=0,
        )
        assert stale["status"] == "stale" and stale["error_kind"] == "stale", stale
        read3 = await h.gw.office_read(ctx, app="excel", op="read_range",
                                       args={"sheet": "Sheet1", "address": "B5"})
        assert read3["values"][0][0] == 45000, read3
        # Saving without an explicit user confirmation is not allowed.
        h.reverse_approve = True
        no_confirm = await h.gw.office_act(ctx, app="excel", op="save", expected_revision=5)
        assert no_confirm["status"] == "refused", no_confirm
        assert len(h.confirmations) == 2 and h.confirmations[-1]["action"] == "office_save"

        evidence["excel"] = {
            "status": "pass",
            "summary_status": summary["status"],
            "steps": steps,
            "formula_before": {"formula": read1["formulas"][0][0], "value": read1["values"][0][0]},
            "deictic_resolution": {
                "reference": resolved.reference, "status": resolved.status,
                "chosen": (resolved.chosen or {}).get("entity_id"),
                "selection_semantic_names": next(
                    (sorted(o.semantic_names) for o in h.context.observations()
                     if o.entity_id == "office:excel:selection"), []),
            },
            "formula_after": {"formula": read2["formulas"][0][0], "value": read2["values"][0][0]},
            "stale_refused": {"status": stale["status"], "error_kind": stale["error_kind"],
                              "value_unchanged": read3["values"][0][0] == 45000},
            "save_as_confirmed": h.confirmations[0]["summary"] if h.confirmations else None,
            "save_declined": {"status": no_confirm["status"], "reason": no_confirm.get("reason")},
            "journal": {"prepared": len(h.prepared), "terminal": len(h.terminal),
                        "actions": sorted({t["action"] for t in h.terminal}),
                        "all_verified": all(t["status"] == "verified" for t in h.terminal[:6]),
                        "raw_values_in_journal": any("values" in (p["args"] or {}) or "12000" in json.dumps(p)
                                                     for p in h.prepared)},
            "presentation_actions": [e["kind"] for e in h.presentation if e["kind"].startswith("action.")],
            "presentation_attempt_ids": sorted({e.get("attempt_id") for e in h.presentation
                                                if e["kind"].startswith("action.")}),
            "file": str(out),
            "file_exists": out.is_file(),
            "file_bytes": out.stat().st_size if out.is_file() else 0,
        }
    except Exception as exc:  # noqa: BLE001
        evidence["excel"] = {"status": "blocked", "error": f"{type(exc).__name__}: {str(exc)[:400]}"}
    finally:
        if adapter is not None:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(1.0)
        evidence.setdefault("cleanup", {})["excel_new_pids_left"] = terminate_new(before, office_pids())


async def run_word(tmp: pathlib.Path, evidence: dict) -> None:
    before = office_pids()
    adapter = None
    try:
        import win32com.client

        def factory():
            app = win32com.client.DispatchEx("Word.Application")
            app.Visible = False
            try:
                app.DisplayAlerts = 0
            except Exception:  # noqa: BLE001
                pass
            app.Documents.Add()
            app.ActiveDocument.Content.Text = "Weekly report\rOld summary\r"
            return app

        adapter = WordComAdapter(app_factory=factory, owned_app=True, timeout=30.0)
        h = Harness(adapter)
        await h.gw.start()
        ctx = make_ctx()
        d0 = await h.gw.office_read(ctx, app="word", op="read_document",
                                    args={"limit_paragraphs": 50, "include_tables": True})
        assert d0["status"] == "ok" and d0["paragraph_count"] >= 2, d0
        rep = await h.gw.office_act(
            ctx, app="word", op="replace_paragraph",
            args={"index": 2, "text": "New verified summary"}, expected_revision=d0["revision"],
        )
        assert rep["status"] == "verified" and rep["office"]["verified"] is True, rep
        tbl = await h.gw.office_act(
            ctx, app="word", op="insert_table",
            args={"rows": 2, "cols": 2, "after_paragraph": 2},
            expected_revision=rep["state_revision"],
        )
        assert tbl["status"] == "verified" and tbl["office"]["table_index"] == 1, tbl
        d1 = await h.gw.office_read(ctx, app="word", op="read_document",
                                    args={"limit_paragraphs": 50, "include_tables": True})
        para = next((p["text"] for p in d1["paragraphs"] if p["index"] == 2), "")
        assert para == "New verified summary", para
        assert d1["tables"] and d1["tables"][0]["rows"] == 2 and d1["tables"][0]["cols"] == 2, d1["tables"]
        sel = await h.gw.office_read(ctx, app="word", op="read_selection")
        assert sel["status"] == "ok", sel
        out = tmp / "v3-word-gateway-smoke.docx"
        saved = await h.gw.office_act(ctx, app="word", op="save_as",
                                      args={"path": str(out)}, expected_revision=tbl["state_revision"])
        assert saved["status"] == "verified" and saved["office"]["saved"] is True, saved
        evidence["word"] = {
            "status": "pass",
            "paragraph_count_before": d0["paragraph_count"],
            "replace_verified": rep["office"]["verified"],
            "replace_text": rep["office"]["text"],
            "table_rows": d1["tables"][0]["rows"],
            "table_cols": d1["tables"][0]["cols"],
            "readback_paragraph": para,
            "selection_ok": sel["status"] == "ok",
            "revision": tbl["state_revision"],
            "save_as_confirmed": h.confirmations[0]["summary"] if h.confirmations else None,
            "confirmations": len(h.confirmations),
            "journal": {"prepared": len(h.prepared), "terminal": len(h.terminal),
                        "actions": sorted({t["action"] for t in h.terminal}),
                        "text_in_journal": any("New verified summary" in json.dumps(p) for p in h.prepared)
                        or any("New verified summary" in json.dumps(t) for t in h.terminal)},
            "presentation_attempt_ids": sorted({e.get("attempt_id") for e in h.presentation
                                                if e["kind"].startswith("action.")}),
            "file": str(out),
            "file_exists": out.is_file(),
            "file_bytes": out.stat().st_size if out.is_file() else 0,
        }
    except Exception as exc:  # noqa: BLE001
        evidence["word"] = {"status": "blocked", "error": f"{type(exc).__name__}: {str(exc)[:400]}"}
    finally:
        if adapter is not None:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(1.0)
        evidence.setdefault("cleanup", {})["word_new_pids_left"] = terminate_new(before, office_pids())


def main() -> int:
    evidence = {
        "date": "2026-12-24",
        "kind": "office-gateway-journal-confirmation-smoke",
        "capabilities": office_com_available(),
        "note": "Isolated hidden DispatchEx instances and temp synthetic files only; never attaches to or closes user Office documents. Not a human acceptance or a model-driven run.",
    }
    with tempfile.TemporaryDirectory(prefix="aivela-office-gw-") as td:
        tmp = pathlib.Path(td)
        asyncio.run(run_excel(tmp, evidence))
        asyncio.run(run_word(tmp, evidence))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if all(evidence.get(k, {}).get("status") == "pass" for k in ("excel", "word")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
