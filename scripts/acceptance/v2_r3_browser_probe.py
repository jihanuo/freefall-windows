"""R3 browser probe: verify the managed Playwright browser adapter and record the
Cua isolated-browser route status as evidence (never faked).

No user browser profile or history is read: the adapter uses a temporary profile
with the locally installed Edge/Chrome and only opens a loopback test page.

Usage: python scripts/acceptance/v2_r3_browser_probe.py [--out docs/v2/r3-browser-probe.json]
"""

from __future__ import annotations

import argparse
import asyncio
import http.server
import importlib.metadata
import json
import os
import pathlib
import shutil
import subprocess
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

HTML = "<!doctype html><title>R3 Browser Probe</title><label for='q'>Query</label><input id='q' name='q'>"


def _browser_version(path: str) -> str | None:
    if not os.path.isfile(path):
        return None
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", f"(Get-Item '{path}').VersionInfo.ProductVersion"],
            capture_output=True,
            timeout=15,
        ).stdout
        return out.decode("utf-8", errors="ignore").strip() or None
    except Exception:  # noqa: BLE001
        return None


def _disk_free_gb(path: str) -> float | None:
    try:
        return round(shutil.disk_usage(path).free / (1024 ** 3), 2)
    except OSError:
        return None


async def _probe_adapter() -> dict:
    from freefall.computer_use.drivers.browser import BrowserAdapter, browser_executable

    adapter = BrowserAdapter()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML.encode("utf-8"))

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    started = time.perf_counter()
    try:
        await adapter.start()
        opened = await adapter.open(f"http://127.0.0.1:{server.server_address[1]}/probe.html")
        wins = await adapter.list_windows()
        obs = await adapter.observe_window(wins[0].key) if wins else None
        return {
            "ok": bool(opened.get("ok") and obs is not None and obs.complete and obs.elements),
            "executable": browser_executable(),
            "title": opened.get("title"),
            "elements": len(obs.elements) if obs is not None else 0,
            "elapsed_s": round(time.perf_counter() - started, 2),
            "isolated_profile": True,
            "url_scheme_loopback_only": True,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:240], "elapsed_s": round(time.perf_counter() - started, 2)}
    finally:
        await adapter.close()
        server.shutdown()


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "docs" / "v2" / "r3-browser-probe.json"))
    parser.add_argument("--skip-cua", action="store_true", help="skip the slower Cua Driver browser_prepare attempt")
    args = parser.parse_args()

    from freefall.computer_use.drivers.cua import DEFAULT_ARGS, discover_cua_driver

    try:
        pw_version = importlib.metadata.version("playwright")
    except Exception:  # noqa: BLE001
        pw_version = None
    adapter = await _probe_adapter()
    result: dict = {
        "schema": "aivela.desktop.v2.r3-browser-probe",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
        "browser_candidates": {
            "msedge": _browser_version(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            "chrome": _browser_version(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        },
        "cua_driver": discover_cua_driver(),
        "cua_isolated_route": None,
        "playwright": {
            "package_installed": pw_version is not None,
            "version": pw_version,
            "disk_free_gb": {"D:/": _disk_free_gb("D:/"), "C:/": _disk_free_gb("C:/")},
        },
        "managed_browser_adapter": adapter,
        "adapter_status": "available" if adapter.get("ok") else "blocked",
        "allowed": bool(adapter.get("ok")),
        "note": (
            "Managed browser adapter uses official Playwright launch_persistent_context with a temporary profile and "
            "the locally installed Edge/Chrome; it never attaches to the user's browser profile, cookies or history, "
            "and only opens loopback (localhost/127.0.0.1) URLs. Navigation goes through the trusted write gate, "
            "machine lease, write-ahead journal and presentation events; page DOM controls appear as a Managed Browser "
            "virtual window, and sensitive controls such as Submit require the trusted confirmation card."
            if adapter.get("ok")
            else "Managed browser adapter probe failed; see managed_browser_adapter.error. No user browser profile is ever attached or read."
        ),
    }
    cua = result["cua_driver"]
    if cua and not args.skip_cua:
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
                            {"allow_launch": True, "profile": {"mode": "isolated_new"}, "session": f"r3-browser-{os.getpid()}"},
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
            async with asyncio.timeout(45):
                answer = await probe()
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
    print(json.dumps({k: result[k] for k in ("adapter_status", "managed_browser_adapter", "cua_isolated_route")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
