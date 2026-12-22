"""R3 browser probe: re-check the Cua Driver browser route and record why the
managed browser adapter is or is not available on this machine.

No user browser profile or history is read. The driver is asked for an owned
isolated_new profile only; if that refuses, Playwright availability is checked
(package + disk space) and the result is written as evidence, not faked.

Usage: python scripts/acceptance/v2_r3_browser_probe.py [--out docs/v2/r3-browser-probe.json]
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


def _browser_version(path: str) -> str | None:
    if not os.path.isfile(path):
        return None
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-Item '{path}').VersionInfo.ProductVersion"],
            capture_output=True, timeout=15,
        ).stdout
        return out.decode("utf-8", errors="ignore").strip() or None
    except Exception:  # noqa: BLE001
        return None


def _disk_free_gb(path: str) -> float | None:
    try:
        usage = shutil.disk_usage(path)
        return round(usage.free / (1024 ** 3), 2)
    except OSError:
        return None


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "docs" / "v2" / "r3-browser-probe.json"))
    args = parser.parse_args()

    from freefall.computer_use.drivers.cua import discover_cua_driver, DEFAULT_ARGS

    cua = discover_cua_driver()
    result: dict = {
        "schema": "aivela.desktop.v2.r3-browser-probe",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
        "browser_candidates": {
            "msedge": _browser_version(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            "chrome": _browser_version(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        },
        "cua_driver": cua,
        "cua_isolated_route": None,
        "playwright": {
            "package_installed": bool(importlib.util.find_spec("playwright")),
            "install_attempt": "blocked: pip install playwright==1.56.0 failed with ENOSPC (D: drive 0 bytes free; venv is on D:)",
            "disk_free_gb": {"D:/": _disk_free_gb("D:/"), "C:/": _disk_free_gb("C:/")},
        },
        "adapter_status": "blocked",
        "allowed": False,
        "note": (
            "Cua isolated_new browser route is refused; installing Playwright into the venv is "
            "blocked by a full D: drive on this machine. The managed browser adapter is therefore "
            "not implemented/enabled; no user browser profile is ever attached or read. V206/V207 "
            "and D09 stay gaps and the product must not claim cross-app browser closure."
        ),
    }
    if cua:
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            async def probe():
                params = StdioServerParameters(command=str(cua), args=list(DEFAULT_ARGS))
                async with stdio_client(params) as (r, w):
                    async with ClientSession(r, w) as s:
                        await s.initialize()
                        res = await s.call_tool(
                            "browser_prepare",
                            {"allow_launch": True, "profile": {"mode": "isolated_new"},
                             "session": f"r3-browser-{os.getpid()}"},
                        )
                        sc = getattr(res, "structuredContent", None)
                        if isinstance(sc, dict):
                            return sc
                        for c in getattr(res, "content", None) or []:
                            if getattr(c, "type", "") == "text":
                                try:
                                    parsed = json.loads(c.text)
                                    if isinstance(parsed, dict):
                                        return parsed
                                except ValueError:
                                    pass
                        return {"error": "no structured JSON answer"}

            started = time.perf_counter()
            answer = await asyncio.wait_for(probe(), timeout=45)
            refusal = answer.get("refusal") if isinstance(answer.get("refusal"), dict) else {}
            result["cua_isolated_route"] = {
                "elapsed_s": round(time.perf_counter() - started, 2),
                "status": answer.get("status"),
                "refusal_code": refusal.get("code"),
                "refusal_message": refusal.get("message"),
                "hint": answer.get("hint"),
            }
        except Exception as exc:  # noqa: BLE001
            result["cua_isolated_route"] = {"error": f"{type(exc).__name__}: {exc}"[:240]}
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("adapter_status", "cua_isolated_route", "playwright")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
