#!/usr/bin/env python3
"""V3 Office COM smoke test using *isolated hidden* Excel/Word instances.

Creates temporary new workbooks/documents through DispatchEx (never attaches
to or closes any user document), exercises the ExcelComAdapter/WordComAdapter
read/write/save/read-back paths on synthetic data, saves into a temp folder,
quits only the instances it created, and writes JSON evidence. No user files
are opened or modified.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use.drivers.office import (  # noqa: E402
    ExcelComAdapter, OfficeError, WordComAdapter, office_com_available,
)

OUT = ROOT / "docs" / "v3" / "runs" / "v3-office-com-2026-12-24.json"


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


def run_excel(tmp: pathlib.Path, evidence: dict) -> None:
    before = office_pids()
    import win32com.client

    def factory():
        app = win32com.client.DispatchEx("Excel.Application")
        app.Visible = False
        app.DisplayAlerts = False
        app.Workbooks.Add()
        return app

    adapter = ExcelComAdapter(app_factory=factory, owned_app=True, timeout=30.0)
    try:
        adapter.write_range("Sheet1", "B2", 12000, expected_revision=0)
        adapter.write_range("Sheet1", "B3", 15000, expected_revision=1)
        adapter.write_range("Sheet1", "B4", 18000, expected_revision=2)
        w = adapter.write_range("Sheet1", "B5", "=SUM(B2:B3)", formulas=True, expected_revision=3)
        read1 = adapter.read_range("Sheet1", "B5")
        w2 = adapter.write_range("Sheet1", "B5", "=SUM(B2:B4)", formulas=True, expected_revision=4)
        read2 = adapter.read_range("Sheet1", "B5")
        out = tmp / "v3-excel-smoke.xlsx"
        saved = adapter.save_as(str(out), expected_revision=5)
        evidence["excel"] = {
            "status": "pass",
            "formula_before": {"formula": w["formulas"][0][0], "value": w["values"][0][0], "readback": read1["values"][0][0]},
            "formula_after": {"formula": w2["formulas"][0][0], "value": w2["values"][0][0], "readback": read2["values"][0][0]},
            "revision": w2["revision"],
            "saved": saved["saved"],
            "file": str(out),
            "file_exists": out.is_file(),
            "file_bytes": out.stat().st_size if out.is_file() else 0,
        }
    except Exception as exc:  # noqa: BLE001
        evidence["excel"] = {"status": "blocked", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    finally:
        try:
            adapter.close()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
        evidence.setdefault("cleanup", {})["excel_new_pids_left"] = terminate_new(before, office_pids())


def run_word(tmp: pathlib.Path, evidence: dict) -> None:
    before = office_pids()
    import win32com.client

    def factory():
        app = win32com.client.DispatchEx("Word.Application")
        app.Visible = False
        try:
            app.DisplayAlerts = 0
        except Exception:  # noqa: BLE001
            pass
        app.Documents.Add()
        return app

    adapter = WordComAdapter(app_factory=factory, owned_app=True, timeout=30.0)
    try:
        # Populate the new isolated document in the STA worker (same app instance).
        def seed(app):
            doc = app.ActiveDocument
            doc.Content.Text = "Weekly report\rOld summary\r"
            return True
        adapter.call(seed)
        d0 = adapter.read_document()
        before_rev = d0["revision"]
        rep = adapter.replace_paragraph(2, "New verified summary", expected_revision=before_rev)
        tbl = adapter.insert_table(2, 2, after_paragraph=2, expected_revision=rep["revision"])
        d1 = adapter.read_document()
        out = tmp / "v3-word-smoke.docx"
        saved = adapter.save_as(str(out), expected_revision=tbl["revision"])
        evidence["word"] = {
            "status": "pass",
            "paragraph_count_before": d0["paragraph_count"],
            "replace_verified": rep["verified"],
            "replace_text": rep["text"],
            "table_rows": d1["tables"][0]["rows"] if d1["tables"] else 0,
            "table_cols": d1["tables"][0]["cols"] if d1["tables"] else 0,
            "readback_paragraph": d1["paragraphs"][1]["text"] if len(d1["paragraphs"]) > 1 else None,
            "revision": tbl["revision"],
            "saved": saved["saved"],
            "file": str(out),
            "file_exists": out.is_file(),
            "file_bytes": out.stat().st_size if out.is_file() else 0,
        }
    except Exception as exc:  # noqa: BLE001
        evidence["word"] = {"status": "blocked", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    finally:
        try:
            adapter.close()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
        evidence.setdefault("cleanup", {})["word_new_pids_left"] = terminate_new(before, office_pids())


def main() -> int:
    evidence = {
        "date": "2026-12-24",
        "kind": "isolated-hidden-office-com-smoke",
        "capabilities": office_com_available(),
        "note": "Creates separate hidden DispatchEx instances and temp files only; never attaches to or closes user Office documents. Synthetic data only; no human acceptance.",
    }
    with tempfile.TemporaryDirectory(prefix="aivela-office-smoke-") as td:
        tmp = pathlib.Path(td)
        run_excel(tmp, evidence)
        run_word(tmp, evidence)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if all(evidence.get(k, {}).get("status") == "pass" for k in ("excel", "word")) else 1


if __name__ == "__main__":
    raise SystemExit(main())
