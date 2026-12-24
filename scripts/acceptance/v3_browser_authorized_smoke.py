#!/usr/bin/env python3
"""V3 Phase 1 WB-2 smoke: managed browser with an explicitly authorized real
domain, through the Gateway path.

Uses the public harmless test page https://example.com (no account, no form
submission, no payment, no user browser profile; temporary Playwright profile
only) with ``authorized_domains=["example.com"]``:

  1. unlisted domain https://iana.org is refused before any browser launch;
  2. authorized open through Gateway -> verified virtual browser window;
  3. DOM observation returns the page's link and the revision is stable across
     identical observations;
  4. clicking the link (which navigates to https://iana.org, outside the
     authorized scope) is refused after the action and the temporary browser
     session is dropped, so the unauthorized page cannot be observed/acted on;
  5. the adapter stays usable and reopens https://example.com with a fresh
     temporary profile.

Writes docs/v3/runs/v3-browser-authorized-2026-12-24.json.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use import ComputerUseGateway, TaskContext  # noqa: E402
from freefall.computer_use.contracts import DriverCapabilities, Refused  # noqa: E402
from freefall.computer_use.drivers.browser import (  # noqa: E402
    BrowserAdapter, BrowserUrlPolicy, HybridDriver, browser_executable,
)

OUT = ROOT / "docs" / "v3" / "runs" / "v3-browser-authorized-2026-12-24.json"
TARGET = "https://example.com/"
OUT_OF_SCOPE = "https://iana.org/"


class DummyPrimary:
    """Only satisfies HybridDriver; the browser virtual window handles all calls."""

    generation = "browser-authorized-smoke-primary"
    capabilities = DriverCapabilities(
        structured=True, background=True, verification="readback",
        screenshots=False, browser=False, launch=True, backend="cua",
    )

    async def start(self):
        return None

    async def close(self):
        return None

    async def list_windows(self, scope=None):
        return []

    async def observe_window(self, *args, **kwargs):
        raise AssertionError("native driver must not observe the virtual browser window")

    async def invoke(self, *args, **kwargs):
        raise AssertionError("native driver must not invoke the virtual browser window")

    async def verify(self, *args, **kwargs):
        return {"status": "unknown"}


def ctx():
    return TaskContext(task_id="browser-smoke", task_revision=0, origin="smoke",
                       attempt_id="att-browser", scope_generation=0)


async def run(evidence: dict) -> None:
    policy = BrowserUrlPolicy.from_config({"authorized_domains": ["example.com"]})
    adapter = BrowserAdapter(url_policy=policy, headless=True)
    driver = HybridDriver(DummyPrimary(), adapter)
    prepared, terminal, presentation = [], [], []
    gw = ComputerUseGateway(
        driver,
        authorize=lambda task_id, revision: True,
        on_prepare=lambda r: prepared.append(dict(r)),
        on_action=lambda r: terminal.append(dict(r)),
        on_presentation=presentation.append,
    )
    await gw.start()
    try:
        # 1. Unlisted domain is refused by the trusted policy before launching.
        try:
            await gw.browser_open(ctx(), url=OUT_OF_SCOPE)
            raise AssertionError("unlisted domain was unexpectedly allowed")
        except Refused as exc:
            evidence["unlisted_domain_refused"] = {"status": "refused", "reason": str(exc)[:160]}
        assert adapter._page is None

        # 2. Authorized open through the Gateway.
        opened = await gw.browser_open(ctx(), url=TARGET)
        assert opened["status"] == "verified", opened
        listed = await gw.list_windows(ctx())
        browser_win = next(w for w in listed["windows"] if w.get("app") == "Managed Browser")
        wid = browser_win["window_id"]

        # 3. Observe: DOM link + stable revision across identical observations.
        view = await gw.observe(ctx(), window_id=wid)
        controls = view["task_view"]["controls"]
        links = [c for c in controls if c.get("role") == "Link"]
        assert links, controls
        link = next((c for c in links if "more information" in str(c.get("name", "")).lower()), links[0])
        rev1 = view["task_view"]["state_revision"]
        view2 = await gw.observe(ctx(), window_id=wid)
        rev2 = view2["task_view"]["state_revision"]
        assert rev1 == rev2, (rev1, rev2)

        # 4. Clicking the link leaves the authorized domain -> refused + session dropped.
        clicked = await gw.act(
            ctx(), action="invoke", entity_id=link["entity_id"], window_id=wid,
            expected_state_revision=rev1,
        )
        assert clicked["status"] == "refused", clicked
        assert "authorized browser scope" in str(clicked.get("reason") or ""), clicked
        assert adapter._page is None
        session_dropped_after_click = adapter._page is None
        assert any("navigation left the authorized browser scope" in e.get("reason", "")
                   for e in policy.denied_events)
        listed_after = await gw.list_windows(ctx())
        managed_after = [w for w in listed_after["windows"] if w.get("app") == "Managed Browser"]
        assert all(w.get("status") != "fresh" for w in managed_after), managed_after
        post_nav_status = [w.get("status") for w in managed_after]

        # 5. Adapter is reusable: reopen the authorized page with a fresh temp profile.
        reopened = await gw.browser_open(ctx(), url=TARGET)
        assert reopened["status"] == "verified", reopened
        listed_re = await gw.list_windows(ctx())
        fresh_win = next(w for w in listed_re["windows"]
                         if w.get("app") == "Managed Browser" and w.get("status") == "fresh")
        view3 = await gw.observe(ctx(), window_id=fresh_win["window_id"])
        assert view3["task_view"]["state_revision"] >= 1

        evidence["authorized_open"] = {
            "url": opened.get("verification", {}).get("url") or TARGET,
            "title": opened.get("verification", {}).get("title"),
            "status": opened["status"],
            "journal_prepared": sum(1 for p in prepared if p.get("action") == "browser_open"),
        }
        evidence["dom_observation"] = {
            "link_name": link.get("name"),
            "link_role": link.get("role"),
            "controls": len(controls),
            "revision": rev1,
            "revision_stable_on_repeat": rev1 == rev2,
        }
        evidence["out_of_scope_navigation"] = {
            "status": clicked["status"],
            "reason": clicked.get("reason"),
            "session_dropped": session_dropped_after_click,
            "managed_windows_after": len(managed_after),
            "managed_window_status_after": post_nav_status,
            "denied_events": list(policy.denied_events),
            "presentation_action_ids": sorted({e.get("attempt_id") for e in presentation
                                               if str(e.get("kind", "")).startswith("action.")}),
        }
        evidence["reopen_after_reset"] = {
            "status": reopened["status"],
            "revision": view3["task_view"]["state_revision"],
        }
    finally:
        try:
            await gw.close()
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    exe = browser_executable()
    evidence = {
        "date": "2026-12-24",
        "kind": "browser-authorized-domain-gateway-smoke",
        "browser_executable": exe,
        "browser_available": bool(exe),
        "target": TARGET,
        "out_of_scope": OUT_OF_SCOPE,
        "authorized_domains": ["example.com"],
        "note": ("Public harmless test page only (no account, no form submit, no payment); "
                 "temporary isolated Playwright profile; no user browser data touched."),
    }
    if not exe:
        evidence["status"] = "blocked"
        evidence["reason"] = "no supported local browser (Edge/Chrome) found"
    else:
        try:
            asyncio.run(run(evidence))
            evidence["status"] = "pass"
        except Exception as exc:  # noqa: BLE001
            evidence["status"] = "blocked"
            evidence["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0 if evidence["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
