#!/usr/bin/env python3
"""V3 WP4 capability probe (read-only; no user apps launched, no API keys read).

Records what is actually available on this machine for the V3 guide:
audio/ASR runtimes, Cua driver, OpenCode, Playwright, pywin32/Office COM,
WebView2 runtime and platform. Missing optional pieces are reported as
``available: false`` and never auto-installed.
"""
from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

OUT = ROOT / "docs" / "v3" / "reuse-probe.json"


def pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except Exception:  # noqa: BLE001
        return None


def has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:  # noqa: BLE001
        return False


def progid_exists(progid: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid + "\\CLSID"):
            return True
    except Exception:  # noqa: BLE001
        return False


def webview2_version() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg

        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(root, r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}", 0, winreg.KEY_READ | view) as key:
                        val, _ = winreg.QueryValueEx(key, "pv")
                        if val:
                            return str(val)
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        pass
    return None


def run_version(cmd: list[str], timeout: float = 10.0) -> str | None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        text = (r.stdout or r.stderr or "").strip().splitlines()
        return text[0][:200] if text else None
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    cua_path = None
    try:
        from freefall.computer_use.drivers.cua import discover_cua_driver

        cua_path = discover_cua_driver()
    except Exception:  # noqa: BLE001
        pass
    opencode = None
    for cand in (
        os.environ.get("AIVELA_OPENCODE_BIN", ""),
        r"D:\tools\opencode-1.19.6\opencode.exe",
        str(ROOT / "resources" / "opencode.exe"),
        shutil.which("opencode") or "",
    ):
        if cand and pathlib.Path(cand).is_file():
            opencode = cand
            break
    try:
        from freefall.audio.streaming import local_asr_capabilities
        asr = local_asr_capabilities()
    except Exception as exc:  # noqa: BLE001
        asr = {"error": type(exc).__name__}
    probe = {
        "schema_version": 1,
        "probe": "aivela-v3-capability",
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "executable": sys.executable,
        },
        "audio_asr": asr,
        "playwright": {"installed": has_module("playwright"), "version": pkg_version("playwright")},
        "pywin32": {"installed": has_module("win32com"), "version": pkg_version("pywin32")},
        "office_com": {
            "excel_progid_present": progid_exists("Excel.Application"),
            "word_progid_present": progid_exists("Word.Application"),
            "note": "ProgID presence only; no Office app was launched by this probe.",
        },
        "cua_driver": {
            "discovered": cua_path,
            "available": bool(cua_path and pathlib.Path(cua_path).is_file()),
            "expected_version": "0.82.1",
            "license": "MIT (external driver, not bundled in this tree)",
        },
        "opencode": {
            "path": opencode,
            "available": bool(opencode),
            "version": run_version([opencode, "--version"]) if opencode else None,
            "expected_version": "1.19.6",
        },
        "webview2": {"version": webview2_version(), "available": bool(webview2_version())},
        "optional_reuse": {
            "sherpa_onnx": {"installed": has_module("sherpa_onnx"), "license_note": "check upstream + model weights before adding"},
            "silero_vad": {"installed": has_module("silero_vad"), "license_note": "check upstream before adding"},
            "pipecat": {"installed": has_module("pipecat"), "license_note": "not needed while existing sources/VAD suffice"},
            "paddleocr": {"installed": has_module("paddleocr")},
        },
        "no_secrets_read": True,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(probe, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(probe, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
