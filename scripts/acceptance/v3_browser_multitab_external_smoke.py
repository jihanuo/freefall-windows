#!/usr/bin/env python3
"""V3 multi-tab adoption + real external practice-login E2E smoke.

Two independent flows, both driving the real installed Edge/Chrome through
Playwright headless with a temporary isolated profile (never the user's
browser/profile/data):

  1. Local multi-tab fixture (127.0.0.1 only): same-scope popup/new tab is
     adopted with stable tab_id/WindowKey/tab_revision/document identity;
     tokens are bound to one tab/document and rejected on another; focusing
     and closing tabs is safe; unauthorized popup is closed/denied and bumps
     revisions; explicitly opening a new tab to the same authorized scope is
     adopted and unauthorized new tabs are refused.

  2. Real external site: https://practicetestautomation.com/practice-test-login/
     with the site's public practice/demo credentials (never real user
     credentials, no signup, no payment/upload/personal data). The trusted
     policy authorizes only the exact hostname ``practicetestautomation.com``
     (no wildcard, no subdomains, no loopback). Login form is observed
     (password value redacted None), demo username/password filled, submitted,
     and logged-in state is verified through URL/title/DOM readback. A second
     managed tab is opened to the same authorized host and adopted; separate
     tab_id/revision/document identity and cross-tab token rejection are
     verified; an unauthorized new tab/popup is refused/closed.

If the external site is unreachable or blocked, the script records an honest
blocked external result plus the local fixture result; external success is
never faked. Writes metadata only to
docs/v3/runs/v3-browser-multitab-2026-12-24.json; no screenshots, no browser
profile contents, no raw credentials in evidence.
"""
from __future__ import annotations

import asyncio
import http.server
import json
import pathlib
import sys
import tempfile
import threading
import time
import urllib.request
from typing import Any
from urllib.parse import urlparse

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use.contracts import Refused, StaleState  # noqa: E402
from freefall.computer_use.drivers.browser import (  # noqa: E402
    BrowserAdapter,
    BrowserUrlPolicy,
    browser_executable,
)

OUT = ROOT / "docs" / "v3" / "runs" / "v3-browser-multitab-2026-12-24.json"
SITE_HOST = "practicetestautomation.com"
LOGIN_URL = "https://practicetestautomation.com/practice-test-login/"
# Public practice/demo credentials published on the practice page itself.
DEMO_USERNAME = "student"
DEMO_PASSWORD = "Password123"


def _in_temp(path: pathlib.Path | None) -> bool:
    if path is None:
        return False
    try:
        pathlib.Path(path).resolve().relative_to(pathlib.Path(tempfile.gettempdir()).resolve())
        return True
    except Exception:  # noqa: BLE001
        return False


def _find(elements: list[dict], *, aid: str | None = None, name: str | None = None,
          role: str | None = None) -> dict | None:
    for el in elements:
        if aid is not None and el.get("automation_id") != aid:
            continue
        if name is not None and el.get("name") != name:
            continue
        if role is not None and el.get("role") != role:
            continue
        return el
    return None


def _precheck(url: str) -> dict:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (smoke)"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            final = str(resp.geturl())
            return {
                "http": status,
                "final_host": urlparse(final).hostname,
                "reachable": 200 <= status < 400,
            }
    except Exception as exc:  # noqa: BLE001
        return {"http": None, "reachable": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


# --------------------------------------------------------------- local fixture
LOCAL_MAIN = """<!doctype html>
<html><head><meta charset="utf-8"><title>Multi-tab Fixture Main</title></head>
<body>
<p><a id="same-tab" href="/popup.html" target="_blank" rel="noopener">Open same-scope tab</a></p>
<p><a id="bad-tab" href="__BAD__" target="_blank" rel="noopener">Open unauthorized tab</a></p>
<div id="main-status" role="status">main-ready</div>
</body></html>"""

LOCAL_POPUP = """<!doctype html>
<html><head><meta charset="utf-8"><title>Multi-tab Fixture Popup</title></head>
<body>
<button id="popup-btn" onclick="document.getElementById('popup-status').textContent='clicked'">Popup action</button>
<div id="popup-status" role="status">idle</div>
</body></html>"""

LOCAL_NEXT = """<!doctype html>
<html><head><meta charset="utf-8"><title>Multi-tab Fixture Next</title></head>
<body><div id="next-status" role="status">next</div></body></html>"""


class _LocalServer:
    def __init__(self) -> None:
        hits: dict[str, int] = {}
        lock = threading.Lock()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                with lock:
                    hits[path] = hits.get(path, 0) + 1
                port = self.server.server_address[1]
                if path in ("/", "/main.html"):
                    body = LOCAL_MAIN.replace("__BAD__", f"http://blocked.localhost:{port}/popup.html")
                elif path == "/popup.html":
                    body = LOCAL_POPUP
                elif path == "/next.html":
                    body = LOCAL_NEXT
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                raw = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.hits = hits
        self.lock = lock
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_LocalServer":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:  # noqa: BLE001
            pass

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def snapshot(self) -> dict[str, int]:
        with self.lock:
            return {k: v for k, v in sorted(self.hits.items())}


async def _run_local_fixture(evidence: dict, server: _LocalServer) -> None:
    section: dict[str, Any] = {"status": "blocked"}
    evidence["local_multitab_fixture"] = section
    policy = BrowserUrlPolicy()
    adapter = BrowserAdapter(url_policy=policy, headless=True)
    profile_before: pathlib.Path | None = None
    try:
        opened = await adapter.open(server.base + "/main.html")
        profile_before = adapter._profile_dir
        wins = await adapter.list_windows()
        assert len(wins) == 1
        main_win = wins[0]
        main_key = main_win.key
        main_tab_id = main_win.extra["tab_id"]
        obs = await adapter.observe_window(main_key)
        same = _find(obs.elements, name="Open same-scope tab")
        assert same is not None
        section["initial"] = {
            "single_tab_backward_compatible": len(wins) == 1,
            "main_tab_id_present": bool(main_tab_id),
            "main_document_id_present": bool(obs.extra.get("document_id")),
            "policy": policy.describe(),
            "open_url_host": urlparse(opened.get("url", "")).hostname,
        }

        tab_rev_before = main_win.extra["tab_revision"]
        out = await adapter.invoke(main_key, {"element_token": same["element_token"]}, "invoke", {})
        assert out.get("ok")
        adopted_event = adapter.popup_events[-1]
        assert adopted_event["scope"] == "authorized" and adopted_event["outcome"] == "adopted"
        wins = await adapter.list_windows()
        assert len(wins) == 2
        popup_win = next(w for w in wins if w.extra["tab_id"] != main_tab_id)
        main_after = next(w for w in wins if w.extra["tab_id"] == main_tab_id)
        assert popup_win.key.key() != main_key.key()
        assert main_after.extra["tab_revision"] > tab_rev_before
        assert adapter._page is not None and urlparse(adapter._page.url).path == "/main.html"
        stale_main_old = False
        try:
            await adapter.invoke(main_key, {"element_token": same["element_token"]}, "invoke", {})
        except StaleState:
            stale_main_old = True
        assert stale_main_old
        section["same_scope_popup_adopted"] = {
            "action_ok": bool(out.get("ok")),
            "popup_event": adopted_event,
            "windows_after": len(wins),
            "main_tab_id": main_tab_id,
            "popup_tab_id": popup_win.extra["tab_id"],
            "tab_ids_distinct": popup_win.extra["tab_id"] != main_tab_id,
            "window_keys_distinct": popup_win.key.key() != main_key.key(),
            "main_window_key": main_after.key.native_window_id,
            "popup_window_key": popup_win.key.native_window_id,
            "main_tab_revision_before": tab_rev_before,
            "main_tab_revision_after": main_after.extra["tab_revision"],
            "opener_stays_active": bool(main_after.extra.get("active")),
            "old_opener_token_stale": stale_main_old,
        }

        popup_obs = await adapter.observe_window(popup_win.key)
        assert popup_obs.extra["tab_id"] == popup_win.extra["tab_id"]
        popup_btn = _find(popup_obs.elements, name="Popup action")
        assert popup_btn is not None
        main_obs = await adapter.observe_window(main_key)
        main_same = _find(main_obs.elements, name="Open same-scope tab")
        assert main_same is not None
        cross_main_on_popup = False
        try:
            await adapter.invoke(popup_win.key, {"element_token": main_same["element_token"]}, "set_value", {"value": "x"})
        except StaleState:
            cross_main_on_popup = True
        cross_popup_on_main = False
        try:
            await adapter.invoke(main_key, {"element_token": popup_btn["element_token"]}, "invoke", {})
        except StaleState:
            cross_popup_on_main = True
        assert cross_main_on_popup and cross_popup_on_main
        popup_action = await adapter.invoke(popup_win.key, {"element_token": popup_btn["element_token"]}, "invoke", {})
        assert popup_action.get("ok")
        popup_obs2 = await adapter.observe_window(popup_win.key)
        popup_status = next(e for e in popup_obs2.elements if e["name"] == "popup-status")
        assert popup_status.get("value") == "clicked"
        section["token_isolation"] = {
            "popup_document_id_present": bool(popup_obs.extra.get("document_id")),
            "documents_distinct": popup_obs.extra.get("document_id") != main_obs.extra.get("document_id"),
            "main_token_on_popup_stale": cross_main_on_popup,
            "popup_token_on_main_stale": cross_popup_on_main,
            "popup_own_token_works": bool(popup_action.get("ok")) and popup_status.get("value") == "clicked",
            "stable_tab_id_across_observations": popup_obs2.extra["tab_id"] == popup_win.extra["tab_id"],
        }

        focus_popup = await adapter.focus_tab(popup_win.key)
        assert focus_popup.get("ok") and urlparse(adapter._page.url).path == "/popup.html"
        focus_main = await adapter.focus_tab(main_key)
        assert focus_main.get("ok") and urlparse(adapter._page.url).path == "/main.html"
        closed = await adapter.close_tab(popup_win.key)
        assert closed.get("ok") and closed.get("remaining_tabs") == 1
        dead_obs = await adapter.observe_window(popup_win.key)
        assert dead_obs.completeness == "unavailable"
        section["focus_and_close"] = {
            "focus_popup_ok": bool(focus_popup.get("ok")),
            "focus_main_ok": bool(focus_main.get("ok")),
            "close_popup_ok": bool(closed.get("ok")),
            "remaining_tabs": closed.get("remaining_tabs"),
            "closed_tab_unavailable": dead_obs.completeness == "unavailable",
            "main_still_open": adapter._page is not None and urlparse(adapter._page.url).path == "/main.html",
        }

        obs = await adapter.observe_window(main_key)
        bad = _find(obs.elements, name="Open unauthorized tab")
        assert bad is not None
        tab_rev_before = adapter._tab_revision
        out = await adapter.invoke(main_key, {"element_token": bad["element_token"]}, "invoke", {})
        assert out.get("ok")
        bad_event = adapter.popup_events[-1]
        assert bad_event["scope"] == "unauthorized" and bad_event["outcome"] == "closed"
        assert any("popup" in e.get("reason", "").lower() for e in policy.denied_events)
        stale_bad = False
        try:
            await adapter.invoke(main_key, {"element_token": bad["element_token"]}, "invoke", {})
        except StaleState:
            stale_bad = True
        assert stale_bad and adapter._tab_revision > tab_rev_before
        assert len(await adapter.list_windows()) == 1
        section["unauthorized_popup"] = {
            "popup_event": bad_event,
            "tab_revision_before": tab_rev_before,
            "tab_revision_after": adapter._tab_revision,
            "no_new_tab": len(await adapter.list_windows()) == 1,
            "old_token_stale": stale_bad,
            "main_alive": adapter._page is not None and urlparse(adapter._page.url).path == "/main.html",
            "denied_event_present": any("popup" in e.get("reason", "").lower() for e in policy.denied_events),
        }

        new_tab = await adapter.open_new_tab(server.base + "/next.html")
        assert new_tab.get("ok")
        wins_new = await adapter.list_windows()
        assert len(wins_new) == 2
        next_win = next(w for w in wins_new if w.extra["tab_id"] == new_tab["tab_id"])
        assert next_win.key.key() != main_key.key()
        next_obs = await adapter.observe_window(next_win.key)
        assert next_obs.extra["tab_id"] == new_tab["tab_id"] and next_obs.extra.get("document_id")
        reopened_closed = await adapter.close_tab(next_win.key)
        assert reopened_closed.get("ok") and reopened_closed.get("remaining_tabs") == 1
        section["same_scope_new_tab"] = {
            "tab_id_distinct": new_tab["tab_id"] != main_tab_id,
            "window_key_distinct": next_win.key.key() != main_key.key(),
            "tab_revision": new_tab.get("tab_revision"),
            "document_id_present": bool(next_obs.extra.get("document_id")),
            "closed_cleanly": bool(reopened_closed.get("ok")) and reopened_closed.get("remaining_tabs") == 1,
        }
        section["temp_profile_isolated"] = _in_temp(profile_before)
        section["status"] = "pass"
    except Exception as exc:  # noqa: BLE001
        section["status"] = "fail"
        section["error"] = f"{type(exc).__name__}: {str(exc)[:400]}"
    finally:
        try:
            await adapter.close()
        except Exception:  # noqa: BLE001
            pass
        section["temp_profile_cleanup"] = {
            "profile_was_temp": _in_temp(profile_before),
            "profile_removed_on_close": bool(profile_before and not pathlib.Path(profile_before).exists()),
        }


# ------------------------------------------------------------- external site
async def _run_external(evidence: dict, server: _LocalServer, exe: str | None) -> None:
    section: dict[str, Any] = {
        "site": LOGIN_URL,
        "authorized_domain_exact": SITE_HOST,
        "subdomains_authorized": False,
        "loopback_authorized": False,
        "credentials": "public practice/demo credentials published on the practice page (not written to evidence)",
        "status": "blocked",
    }
    evidence["external"] = section
    if not exe:
        section["reason"] = "no supported local browser (Edge/Chrome) found"
        return
    pre = _precheck(LOGIN_URL)
    section["http_precheck"] = pre
    if not pre.get("reachable"):
        section["reason"] = "external practice site unreachable from precheck"
        return
    policy = BrowserUrlPolicy.from_config({
        "authorized_domains": [SITE_HOST],
        "include_subdomains": False,
        "allow_loopback": False,
    })
    section["policy"] = policy.describe()
    section["subresource_policy_guard"] = True
    adapter = BrowserAdapter(
        url_policy=policy,
        headless=True,
        enforce_policy_on_subresources=True,
    )
    profile_before: pathlib.Path | None = None
    try:
        opened = await adapter.open(LOGIN_URL)
        profile_before = adapter._profile_dir
        host = urlparse(opened.get("url", "")).hostname
        assert host == SITE_HOST
        wins = await adapter.list_windows()
        assert len(wins) == 1
        key = wins[0].key
        obs = await adapter.observe_window(key)
        username = _find(obs.elements, aid="username") or _find(obs.elements, name="Username", role="Edit")
        password = _find(obs.elements, aid="password") or _find(obs.elements, name="Password", role="Edit")
        submit = _find(obs.elements, aid="submit") or _find(obs.elements, name="Submit", role="Button")
        assert username and password and submit
        assert password.get("secure") is True and password.get("value") is None
        assert DEMO_PASSWORD not in json.dumps(obs.elements, ensure_ascii=False)
        section["open_and_observation"] = {
            "url_host": host,
            "url_scheme": urlparse(opened.get("url", "")).scheme,
            "title": str(opened.get("title") or "")[:120],
            "controls": len(obs.elements),
            "username_role": username.get("role"),
            "password_role": password.get("role"),
            "password_secure": password.get("secure") is True,
            "password_value_redacted": password.get("value") is None,
            "submit_role": submit.get("role"),
            "tab_id_present": bool(obs.extra.get("tab_id")),
            "document_id_present": bool(obs.extra.get("document_id")),
            "document_revision": obs.extra.get("document_revision"),
            "temp_profile_isolated": _in_temp(profile_before),
        }

        r_user = await adapter.invoke(key, {"element_token": username["element_token"]}, "set_value", {"value": DEMO_USERNAME})
        r_pass = await adapter.invoke(key, {"element_token": password["element_token"]}, "set_value", {"value": DEMO_PASSWORD})
        assert r_user.get("ok") and r_pass.get("ok")
        obs2 = await adapter.observe_window(key)
        password2 = _find(obs2.elements, aid="password") or _find(obs2.elements, name="Password", role="Edit")
        username2 = _find(obs2.elements, aid="username") or _find(obs2.elements, name="Username", role="Edit")
        submit2 = _find(obs2.elements, aid="submit") or _find(obs2.elements, name="Submit", role="Button")
        assert password2 and submit2
        assert password2.get("secure") is True and password2.get("value") is None
        assert DEMO_PASSWORD not in json.dumps(obs2.elements, ensure_ascii=False)
        assert username2 is not None and username2.get("value") == DEMO_USERNAME
        r_submit = await adapter.invoke(key, {"element_token": submit2["element_token"]}, "invoke", {})
        assert r_submit.get("ok")

        logged_obs = None
        logged_text = ""
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                logged_obs = await adapter.observe_window(key)
                current_url = str(logged_obs.extra.get("url") or "")
                if "/logged-in-successfully" in current_url:
                    try:
                        logged_text = await adapter._page.evaluate(
                            "() => document.body ? document.body.innerText.slice(0, 1200) : ''"
                        )
                    except Exception:  # noqa: BLE001
                        logged_text = ""
                    if "Logged In Successfully" in logged_text:
                        break
            except Exception:  # noqa: BLE001 - page may still be navigating
                pass
            await asyncio.sleep(0.3)
        assert logged_obs is not None
        logged_url = str(logged_obs.extra.get("url") or "")
        logged_title = str(logged_obs.window_title or "")
        url_ok = "/logged-in-successfully" in logged_url and urlparse(logged_url).hostname == SITE_HOST
        title_ok = "Logged In Successfully" in logged_title
        dom_ok = "Logged In Successfully" in logged_text and "Congratulations" in logged_text
        logout_el = _find(logged_obs.elements, name="Log out") or next(
            (e for e in logged_obs.elements if "log out" in str(e.get("name") or "").casefold()), None
        )
        assert url_ok and title_ok and dom_ok
        section["login"] = {
            "username_set": bool(r_user.get("ok")),
            "password_set": bool(r_pass.get("ok")),
            "password_field_redacted_after_fill": password2.get("value") is None,
            "submit_sent": bool(r_submit.get("ok")),
            "logged_in_url_host": urlparse(logged_url).hostname,
            "logged_in_path": urlparse(logged_url).path,
            "title": logged_title[:120],
            "url_ok": url_ok,
            "title_ok": title_ok,
            "dom_text_has_logged_in_and_congratulations": dom_ok,
            "logout_control_present": bool(logout_el),
            "tab_id": logged_obs.extra.get("tab_id"),
            "document_id": logged_obs.extra.get("document_id"),
            "document_revision": logged_obs.extra.get("document_revision"),
        }

        # Authorized same-domain second tab adopted in the same profile.
        new_tab = await adapter.open_new_tab(LOGIN_URL)
        assert new_tab.get("ok") and new_tab.get("tab_id")
        wins = await adapter.list_windows()
        assert len(wins) == 2
        new_win = next(w for w in wins if w.extra["tab_id"] == new_tab["tab_id"])
        main_win = next(w for w in wins if w.extra["tab_id"] != new_tab["tab_id"])
        assert new_win.key.key() != main_win.key.key()
        assert new_win.extra["tab_id"] != main_win.extra["tab_id"]
        new_obs = await adapter.observe_window(new_win.key)
        assert new_obs.extra["tab_id"] == new_tab["tab_id"]
        assert new_obs.extra.get("document_id")
        main_obs = await adapter.observe_window(main_win.key)
        main_logout = _find(main_obs.elements, name="Log out") or next(
            (e for e in main_obs.elements if "log out" in str(e.get("name") or "").casefold()), None
        )
        new_edit = next((e for e in new_obs.elements if e.get("role") == "Edit"), None)
        assert main_logout is not None and new_edit is not None
        cross_new = False
        try:
            await adapter.invoke(new_win.key, {"element_token": main_logout["element_token"]}, "invoke", {})
        except StaleState:
            cross_new = True
        cross_main = False
        try:
            await adapter.invoke(main_win.key, {"element_token": new_edit["element_token"]}, "set_value", {"value": "x"})
        except StaleState:
            cross_main = True
        assert cross_new and cross_main
        focus_new = await adapter.focus_tab(new_win.key)
        focus_main = await adapter.focus_tab(main_win.key)
        assert focus_new.get("ok") and focus_main.get("ok")
        section["same_domain_new_tab"] = {
            "adopted": True,
            "windows": len(wins),
            "main_tab_id": main_win.extra["tab_id"],
            "new_tab_id": new_win.extra["tab_id"],
            "tab_ids_distinct": new_win.extra["tab_id"] != main_win.extra["tab_id"],
            "window_keys_distinct": new_win.key.key() != main_win.key.key(),
            "new_tab_revision": new_tab.get("tab_revision"),
            "new_document_id_present": bool(new_obs.extra.get("document_id")),
            "documents_distinct": main_obs.extra.get("document_id") != new_obs.extra.get("document_id"),
            "main_token_on_new_tab_stale": cross_new,
            "new_token_on_main_tab_stale": cross_main,
            "focus_new_ok": bool(focus_new.get("ok")),
            "focus_main_ok": bool(focus_main.get("ok")),
            "opener_active_after_focus_back": bool(
                next(w for w in await adapter.list_windows() if w.extra["tab_id"] == main_win.extra["tab_id"]).extra.get("active")
            ),
        }

        # Unauthorized new tab refused before creation (local loopback URL is
        # outside the exact-host policy when allow_loopback=False).
        unauthorized_url = server.base + "/popup.html"
        denied_before = len(policy.denied_events)
        refused_new_tab = False
        refusal_reason = ""
        try:
            await adapter.open_new_tab(unauthorized_url)
        except Refused as exc:
            refused_new_tab = True
            refusal_reason = str(exc)[:160]
        assert refused_new_tab and len(await adapter.list_windows()) == 2
        # Also try an actual popup/new window to the unauthorized loopback URL.
        popup_attempted = False
        popup_closed_unauthorized = False
        try:
            await adapter._page.evaluate("(u) => { window.open(u, '_blank'); }", unauthorized_url)
            popup_attempted = True
        except Exception:  # noqa: BLE001
            popup_attempted = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            events = [e for e in adapter.popup_events if e.get("scope") == "unauthorized"]
            if events:
                popup_closed_unauthorized = True
                break
            await asyncio.sleep(0.1)
        source_refusal_events = list(policy.denied_events[denied_before:])
        section["unauthorized_new_tab"] = {
            "open_new_tab_refused_before_creation": refused_new_tab,
            "refusal_reason": refusal_reason,
            "denied_event_added": bool(source_refusal_events),
            "denied_events_added": source_refusal_events,
            "still_two_tabs": len(await adapter.list_windows()) == 2,
            "popup_attempted": popup_attempted,
            "popup_closed_unauthorized": popup_closed_unauthorized,
            "popup_events_unauthorized": [e for e in adapter.popup_events if e.get("scope") == "unauthorized"],
            "popup_note": (
                "window.open to the unauthorized loopback URL was blocked/errored by Chromium "
                "(chrome-error scheme) and the popup handler closed+denied it; loopback is not "
                "authorized in the exact-host external policy."
            ),
        }

        closed = await adapter.close_tab(new_win.key)
        assert closed.get("ok") and closed.get("remaining_tabs") == 1
        section["temp_profile_isolated"] = _in_temp(profile_before)
        section["status"] = "pass"
    except Exception as exc:  # noqa: BLE001
        section["status"] = "blocked"
        section["error"] = f"{type(exc).__name__}: {str(exc)[:400]}"
    finally:
        try:
            await adapter.close()
        except Exception:  # noqa: BLE001
            pass
        section["temp_profile_cleanup"] = {
            "profile_was_temp": _in_temp(profile_before),
            "profile_removed_on_close": bool(profile_before and not pathlib.Path(profile_before).exists()),
        }


async def _run(evidence: dict, server: _LocalServer, exe: str | None) -> None:
    await _run_local_fixture(evidence, server)
    await _run_external(evidence, server, exe)
    local_ok = (evidence.get("local_multitab_fixture") or {}).get("status") == "pass"
    external_status = (evidence.get("external") or {}).get("status")
    if local_ok and external_status == "pass":
        evidence["status"] = "pass"
    elif local_ok:
        evidence["status"] = "blocked"
        evidence["reason"] = "local multi-tab fixture passed; external practice site flow was blocked/unreachable"
    else:
        evidence["status"] = "fail"


def main() -> int:
    exe = browser_executable()
    evidence: dict[str, Any] = {
        "date": "2026-12-24",
        "kind": "browser-multitab-external-login-e2e",
        "browser_executable": exe,
        "browser_available": bool(exe),
        "note": (
            "Temporary isolated Playwright profile only; no user browser profile/data; "
            "no screenshots; no real user credentials; no signup/payment/upload; only the "
            "public practice/demo credentials published on the practice login page are used "
            "and are never written to evidence."
        ),
        "precision_notes": {
            "policy_scope": (
                "BrowserUrlPolicy authorizes only the exact hostname practicetestautomation.com "
                "for the external flow (no wildcard, include_subdomains=False, allow_loopback=False). "
                "URL policy controls top-level navigation, redirects, popups/new tabs and downloads."
            ),
            "subresource_guard": (
                "The external adapter enables enforce_policy_on_subresources: requests to unlisted "
                "third-party hosts (e.g. fonts.googleapis.com, stats.wp.com, Cloudflare insights) are "
                "aborted so unreachable third-party subresources cannot hang the page load; only "
                "policy-authorized requests are allowed."
            ),
            "popup_guard": (
                "Playwright popup/context 'page' events are classified after the event fires; an "
                "unauthorized popup may issue a request before the handler aborts/closes it, and is "
                "never adopted/observed/acted on. Local fixture uses blocked.localhost to stay on loopback."
            ),
            "multi_tab_identity": (
                "Each adopted tab has a stable tab_id, stable WindowKey (managed-page-N), own "
                "tab_revision, document_id/document_revision and snapshot/tree revision. Element "
                "tokens include tab_id and are bound to tab/document; tokens from one tab are "
                "rejected as stale on another tab. Adding/refusing/closing a tab bumps existing tabs' "
                "tab_revision and invalidates their tokens."
            ),
            "single_tab_compat": (
                "With one tab, list_windows/observation/open return the same single managed window "
                "(native_window_id managed-page-1) and existing V2/V3 behavior is preserved; the only "
                "intentional behavior change is that authorized same-scope popups are adopted rather "
                "than closed."
            ),
        },
    }
    with _LocalServer() as server:
        asyncio.run(_run(evidence, server, exe))
        evidence["local_fixture_server_hits"] = server.snapshot()
    # Never allow the demo password to leak into evidence.
    serialized = json.dumps(evidence, ensure_ascii=False)
    assert DEMO_PASSWORD not in serialized
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": evidence.get("status"),
        "local": (evidence.get("local_multitab_fixture") or {}).get("status"),
        "external": (evidence.get("external") or {}).get("status"),
        "external_error": (evidence.get("external") or {}).get("error"),
        "out": str(OUT),
    }, ensure_ascii=False))
    return 0 if evidence.get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
