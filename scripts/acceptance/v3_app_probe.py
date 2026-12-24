#!/usr/bin/env python3
"""V3 Phase 0 — read-only app capability probe and coverage report.

Detects installed executables (registry App Paths + PATH + common folders),
runtime capabilities (Cua/Office COM/Playwright/sherpa-onnx) and scores the
builtin AppProfiles using CapabilityProbe. It never enumerates user windows,
captures the screen, opens documents, or reads user files; only executable
paths and capability flags are checked.

Outputs:
  docs/v3/app-profiles.json   (machine-readable profile table)
  docs/v3/app-coverage.json   (environment + probe results + evidence checks)
"""
from __future__ import annotations

import json
import os
import pathlib
import platform
import shutil
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use.apps import (  # noqa: E402
    CapabilityProbe, ProbeSignals, builtin_profiles,
)
from freefall.computer_use.apps.adapter import AppCapabilities  # noqa: E402,F401
from freefall.computer_use.apps.profile import AppProfileStore  # noqa: E402

OUT_PROFILES = ROOT / "docs" / "v3" / "app-profiles.json"
OUT_COVERAGE = ROOT / "docs" / "v3" / "app-coverage.json"


def find_executable(names: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for name in names:
        candidates: list[str] = []
        which = shutil.which(name)
        if which:
            candidates.append(which)
        # Registry App Paths (Windows) — read-only query.
        if os.name == "nt":
            try:
                import winreg

                for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                    for sub in (rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}",):
                        try:
                            with winreg.OpenKey(hive, sub) as k:
                                val, _ = winreg.QueryValueEx(k, "")
                                if val:
                                    candidates.append(str(val).strip('"'))
                        except Exception:  # noqa: BLE001
                            pass
            except Exception:  # noqa: BLE001
                pass
        for base in (
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", "") + r"\Programs" if os.environ.get("LOCALAPPDATA") else "",
        ):
            if not base:
                continue
            candidates.append(os.path.join(base, name))
        for cand in candidates:
            try:
                if cand and pathlib.Path(cand).is_file():
                    norm = str(pathlib.Path(cand))
                    key = os.path.normcase(norm)
                    if key not in seen:
                        seen.add(key)
                        found.append(norm)
            except Exception:  # noqa: BLE001
                continue
    return found


def environment() -> dict:
    env: dict = {
        "platform": {
            "system": platform.system(), "release": platform.release(),
            "machine": platform.machine(), "python": platform.python_version(),
        },
        "cua_driver": {"available": False, "path": None, "expected_version": "0.82.1"},
        "office_com": {"pywin32": False, "excel": False, "word": False},
        "playwright": {"installed": False, "version": None},
        "sherpa_asr": {"installed": False, "model_available": False},
        "visual_fallback": {"available": False, "note": "local OCR visual fallback not probed"},
    }
    try:
        from freefall.computer_use.drivers.cua import discover_cua_driver
        p = discover_cua_driver()
        env["cua_driver"] = {"available": bool(p and pathlib.Path(p).is_file()), "path": p, "expected_version": "0.82.1"}
    except Exception:  # noqa: BLE001
        pass
    try:
        from freefall.computer_use.drivers.office import office_com_available
        env["office_com"] = office_com_available()
    except Exception:  # noqa: BLE001
        pass
    try:
        import importlib.metadata
        import importlib.util
        installed = importlib.util.find_spec("playwright") is not None
        ver = None
        try:
            ver = importlib.metadata.version("playwright")
        except Exception:  # noqa: BLE001
            pass
        env["playwright"] = {"installed": installed, "version": ver}
    except Exception:  # noqa: BLE001
        pass
    try:
        from freefall.audio.streaming import local_asr_capabilities
        cap = local_asr_capabilities()
        env["sherpa_asr"] = {
            "installed": bool(cap.get("sherpa_onnx_installed")),
            "model_available": bool(cap.get("sherpa_model_available")),
            "adapter": bool(cap.get("local_streaming_adapter")),
        }
    except Exception:  # noqa: BLE001
        pass
    try:
        from freefall.computer_use.visual import local_ocr_capabilities, omniparser_v3_status
        ocr = local_ocr_capabilities()
        omni = omniparser_v3_status()
        env["visual_fallback"] = {
            "available": bool(ocr.get("available")),
            "ocr_engine": ocr.get("engine"),
            "ocr_version": ocr.get("version"),
            "ocr_license": ocr.get("license"),
            "ocr_models": ocr.get("models", []),
            "omniparser_v3_available": bool(omni.get("available")),
            "note": "local OCR text-region visual fallback; optional OmniParser v3 icon detector needs verified external weights + torch runtime",
        }
    except Exception:  # noqa: BLE001
        pass
    return env


def main() -> int:
    env = environment()
    profiles = builtin_profiles()
    store = AppProfileStore()
    for p in profiles:
        store.add(p)
    office = env.get("office_com", {})
    probe = CapabilityProbe(
        profiles=store,
        cua_available=bool(env["cua_driver"]["available"]),
        office_available=bool(office.get("excel") and office.get("word")),
        browser_available=bool(env["playwright"]["installed"]),
        visual_available=bool(env["visual_fallback"]["available"]),
    )
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    coverage_rows = []
    summary = {"grades": {"A": 0, "B": 0, "C": 0, "D": 0}, "status": {}, "installed_profiles": 0}
    for p in profiles:
        installed = find_executable(p.executables) if p.executables else []
        ev = {path: (ROOT / path).is_file() for path in p.evidence}
        sig = ProbeSignals(
            app_id=p.app_id,
            executable=installed[0] if installed else "",
            process_name=p.executables[0] if p.executables else "",
            com_progid="Excel.Application" if p.app_id == "excel" else ("Word.Application" if p.app_id == "word" else ""),
        )
        res = probe.probe(sig, profile=p)
        row = {
            "app_id": p.app_id,
            "display_name": p.display_name,
            "coverage": p.coverage,
            "target_coverage": p.target_coverage,
            "status": p.status,
            "installed_executables": installed,
            "evidence": ev,
            "probe": res.as_dict(),
            "available_adapters": [a.adapter_id for a in res.adapters],
            "limits": list(p.known_limits),
        }
        coverage_rows.append(row)
        summary["grades"][p.coverage] += 1
        summary["status"][p.status] = summary["status"].get(p.status, 0) + 1
        if installed:
            summary["installed_profiles"] += 1
    OUT_PROFILES.parent.mkdir(parents=True, exist_ok=True)
    OUT_PROFILES.write_text(json.dumps({
        "schema_version": 1, "generated_at": now, "platform": env["platform"],
        "profiles": store.as_list(),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    OUT_COVERAGE.write_text(json.dumps({
        "schema_version": 1, "generated_at": now, "environment": env,
        "profiles": coverage_rows, "summary": summary,
        "notes": [
            "Read-only probe: no user windows enumerated, no screenshots, no user documents opened; executable paths and capability flags only.",
            "Grades A/B are evidence-backed scope in docs/v3; C/D are best-effort/planned/blocked and must not be marketed as verified.",
            "Evidence paths are relative to the repository root and are existence-checked only.",
        ],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"environment: cua={env['cua_driver']['available']} office={office.get('excel') and office.get('word')} playwright={env['playwright']['installed']} sherpa={env['sherpa_asr'].get('adapter')}")
    print(f"profiles: {len(profiles)}  grades={summary['grades']}  installed={summary['installed_profiles']}")
    for r in coverage_rows:
        ev_missing = [k for k, v in r["evidence"].items() if not v]
        print(f"  {r['app_id']:20s} {r['coverage']}->{r['target_coverage']} {r['status']:18s} exe={len(r['installed_executables'])} adapters={r['available_adapters']}" + (f" missing_evidence={ev_missing}" if ev_missing else ""))
    print("wrote", OUT_PROFILES)
    print("wrote", OUT_COVERAGE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
