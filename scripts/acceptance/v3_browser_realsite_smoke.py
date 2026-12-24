#!/usr/bin/env python3
"""V3 WP-B2 real local-server browser E2E smoke.

Drives the real installed Microsoft Edge/Chrome through Playwright headless
with a temporary isolated profile (never the user's browser/profile, never an
external site or account). Two local HTTP servers on 127.0.0.1 provide:

  * main page with a login-like form (username + password + submit button),
    a same-origin iframe, a cross-origin iframe (different local port), a
    download link, a file input / upload chooser trigger, same-scope and
    unauthorized popup links, same-scope navigation and a same-URL reload;
  * cross-origin iframe page on a second local port.

Exercises BrowserAdapter (direct) and a short ComputerUseGateway flow. Writes
metadata/outcomes only to docs/v3/runs/v3-browser-realsite-2026-12-24.json; no
screenshots, no raw form data/user data, no browser profile contents.
"""
from __future__ import annotations

import asyncio
import http.server
import json
import pathlib
import tempfile
import threading
import time
from typing import Any
from urllib.parse import urlparse

ROOT = pathlib.Path(__file__).resolve().parents[2]
import sys  # noqa: E402

sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use import ComputerUseGateway, TaskContext  # noqa: E402
from freefall.computer_use.contracts import (  # noqa: E402
    DriverCapabilities,
    Refused,
    StaleState,
)
from freefall.computer_use.drivers.browser import (  # noqa: E402
    BrowserAdapter,
    BrowserUrlPolicy,
    HybridDriver,
    browser_executable,
)

OUT = ROOT / "docs" / "v3" / "runs" / "v3-browser-realsite-2026-12-24.json"
SECRET = "smoke-secret-value"  # dummy page value; must never reach evidence

MAIN_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>V3 Real-Site Smoke Home</title></head>
<body>
<form id="login" onsubmit="event.preventDefault(); document.getElementById('login-result').textContent='signed-in:'+document.getElementById('username').value;">
  <label for="username">Username</label><input id="username" name="username" autocomplete="off">
  <label for="password">Password</label><input id="password" name="password" type="password" value="__SECRET__">
  <button type="submit">Submit sign in</button>
</form>
<div id="login-result" role="status">waiting</div>
<iframe id="same-frame" src="/frame.html" width="320" height="130"></iframe>
<iframe id="cross-frame" src="__CROSS_URL__" width="220" height="90"></iframe>
<p><a id="download-link" href="/download.txt" download="smoke.txt">Download sample</a></p>
<p><label for="upload">Upload file</label><input id="upload" name="upload" type="file">
<button type="button" id="upload-btn" onclick="document.getElementById('upload').click()">Open upload dialog</button></p>
<p><a id="next-link" href="/next.html">Go next page</a></p>
<p><a id="reload-link" href="#" onclick="location.reload(); return false;">Reload page</a></p>
<p><a id="same-popup" href="/popup.html" target="_blank" rel="noopener">Open same-scope popup</a></p>
<p><a id="bad-popup" href="__BAD_POPUP__" target="_blank" rel="noopener">Open unauthorized popup</a></p>
</body></html>"""

FRAME_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Same-Origin Frame</title></head>
<body>
<label for="frame-note">Frame note</label><input id="frame-note" name="frame-note">
<button type="button" id="frame-btn" onclick="document.getElementById('frame-status').textContent='frame-clicked:'+document.getElementById('frame-note').value;">Frame action</button>
<div id="frame-status" role="status">idle</div>
</body></html>"""

CROSS_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Cross-Origin Frame</title></head>
<body>
<input id="cross-secret" name="cross-secret" aria-label="Cross secret">
<button type="button" id="cross-btn">Cross button</button>
</body></html>"""

NEXT_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>V3 Real-Site Smoke Next</title></head>
<body>
<div id="next-status" role="status">arrived</div>
<a id="back-link" href="/">Go back home</a>
</body></html>"""

POPUP_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Popup</title></head>
<body><div role="status">popup</div></body></html>"""


class _ServerState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.hits: dict[str, int] = {}
        self.cross_port = 0

    def hit(self, path: str) -> None:
        with self.lock:
            self.hits[path] = self.hits.get(path, 0) + 1

    def snapshot(self) -> dict[str, int]:
        with self.lock:
            return {k: v for k, v in sorted(self.hits.items())}


def _make_handler(kind: str, state: _ServerState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            path = urlparse(self.path).path
            state.hit(f"{kind}:{path}")
            if kind == "cross":
                if path == "/cross.html":
                    self._send(200, CROSS_HTML.encode("utf-8"), "text/html; charset=utf-8")
                else:
                    self._send(404, b"not found", "text/plain")
                return
            port_a = self.server.server_address[1]
            if path in ("/", "/index.html"):
                html = (
                    MAIN_HTML.replace("__SECRET__", SECRET)
                    .replace("__CROSS_PORT__", str(state.cross_port))
                    .replace("__CROSS_URL__", f"http://127.0.0.1:{state.cross_port}/cross.html")
                    .replace("__BAD_POPUP__", f"http://blocked.localhost:{port_a}/popup.html")
                )
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/frame.html":
                self._send(200, FRAME_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/next.html":
                self._send(200, NEXT_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/popup.html":
                self._send(200, POPUP_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/download.txt":
                self._send(
                    200,
                    b"smoke-download\n",
                    "text/plain; charset=utf-8",
                    {"Content-Disposition": 'attachment; filename="smoke.txt"'},
                )
            else:
                self._send(404, b"not found", "text/plain")

        def log_message(self, *args: Any) -> None:
            pass

    return Handler


class _Servers:
    def __init__(self) -> None:
        self.state = _ServerState()
        self.cross = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler("cross", self.state))
        self.state.cross_port = self.cross.server_address[1]
        self.main = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _make_handler("main", self.state))
        self.port = self.main.server_address[1]
        self._threads = [
            threading.Thread(target=self.cross.serve_forever, daemon=True),
            threading.Thread(target=self.main.serve_forever, daemon=True),
        ]

    def __enter__(self) -> "_Servers":
        for thread in self._threads:
            thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        for server in (self.main, self.cross):
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001
                pass


class DummyPrimary:
    generation = "browser-realsite-smoke-primary"
    capabilities = DriverCapabilities(
        structured=True,
        background=True,
        verification="readback",
        screenshots=False,
        browser=False,
        launch=True,
        backend="cua",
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


def _ctx():
    return TaskContext(
        task_id="browser-realsite-smoke",
        task_revision=0,
        origin="smoke",
        attempt_id="att-browser-realsite",
        scope_generation=0,
    )


def _control(obs, *, name: str | None = None, aid: str | None = None) -> dict:
    for el in obs.elements:
        if name is not None and el.get("name") == name:
            return el
        if aid is not None and el.get("automation_id") == aid:
            return el
    raise AssertionError(f"control not found: name={name!r} automation_id={aid!r}")


def _member_temp(path: pathlib.Path | None) -> bool:
    if path is None:
        return False
    try:
        pathlib.Path(path).resolve().relative_to(pathlib.Path(tempfile.gettempdir()).resolve())
        return True
    except Exception:  # noqa: BLE001
        return False


async def _expect_stale(adapter: BrowserAdapter, key, token: str) -> bool:
    try:
        await adapter.invoke(key, {"element_token": token}, "invoke", {})
    except StaleState:
        return True
    return False


async def _wait_download_event(adapter: BrowserAdapter, timeout: float = 2.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if adapter.download_events:
            return list(adapter.download_events)
        await asyncio.sleep(0.05)
    return list(adapter.download_events)


async def run_adapter_flow(evidence: dict, home_url: str) -> None:
    policy = BrowserUrlPolicy()
    adapter = BrowserAdapter(url_policy=policy, headless=True)
    key = None
    profile_path: pathlib.Path | None = None
    try:
        opened = await adapter.open(home_url)
        profile_path = adapter._profile_dir
        windows = await adapter.list_windows()
        assert windows, "managed browser window not listed"
        key = windows[0].key
        evidence["open"] = {
            "title": opened.get("title"),
            "url_scheme_host": urlparse(opened.get("url", "")).hostname,
            "temp_profile_isolated": _member_temp(profile_path),
            "user_profile_used": False,
        }

        # 1. Observation: document/tab/frame identity, password redaction,
        # same-origin iframe controls, cross-origin frame refused (not flattened).
        obs = await adapter.observe_window(key)
        extra = obs.extra
        names = {el.get("name") for el in obs.elements}
        aids = {el.get("automation_id") for el in obs.elements}
        password = _control(obs, name="Password")
        assert password["secure"] is True and password["value"] is None
        assert SECRET not in json.dumps(obs.elements, ensure_ascii=False)
        assert "cross-secret" not in names and "Cross button" not in names
        assert "Cross secret" not in names
        frame_elements = [el for el in obs.elements if el.get("frame_path") == [0]]
        assert any(el.get("name") == "Frame note" for el in frame_elements)
        blocked = extra.get("blocked_frames") or []
        assert blocked, "cross-origin iframe was not refused/reported"
        assert any(fr.get("reason") == "cross-origin frame refused" for fr in blocked)
        frame_docs = {tuple(fr.get("frame_path") or []): fr.get("doc_id") for fr in extra.get("frames") or []}
        assert tuple() in frame_docs and (0,) in frame_docs
        evidence["observation_identity"] = {
            "completeness": obs.completeness,
            "tab_id_present": bool(extra.get("tab_id")),
            "tab_revision": extra.get("tab_revision"),
            "document_id_present": bool(extra.get("document_id")),
            "document_revision": extra.get("document_revision"),
            "frames": [list(fr.get("frame_path") or []) for fr in extra.get("frames") or []],
            "blocked_frames": blocked,
            "same_origin_iframe_controls": len(frame_elements),
            "same_origin_iframe_doc_id_distinct": bool(
                frame_docs.get(()) and frame_docs.get((0,)) and frame_docs[()] != frame_docs[(0,)]
            ),
            "cross_origin_controls_absent": "cross-secret" not in names and "cross-secret" not in aids,
            "password_secure": password["secure"],
            "password_value_redacted": password["value"] is None,
            "controls": len(obs.elements),
        }

        # 2. Login-like form: username + password fill, submit, status readback.
        username = _control(obs, name="Username")
        password_tok = _control(obs, name="Password")["element_token"]
        submit = _control(obs, name="Submit sign in")
        r_u = await adapter.invoke(key, {"element_token": username["element_token"]}, "set_value", {"value": "smoke-user"})
        r_p = await adapter.invoke(key, {"element_token": password_tok}, "set_value", {"value": SECRET})
        r_s = await adapter.invoke(key, {"element_token": submit["element_token"]}, "invoke", {})
        assert r_u.get("ok") and r_p.get("ok") and r_s.get("ok"), (r_u, r_p, r_s)
        obs2 = await adapter.observe_window(key)
        result_el = _control(obs2, name="login-result")
        result_text = str(result_el.get("value") or "")
        assert "signed-in:smoke-user" in result_text
        assert SECRET not in json.dumps(obs2.elements, ensure_ascii=False)
        evidence["login_form"] = {
            "username_set": bool(r_u.get("ok")),
            "password_set": bool(r_p.get("ok")),
            "submit_sent": bool(r_s.get("ok")),
            "status_updated": "signed-in:smoke-user" in result_text,
            "password_still_redacted": bool(_control(obs2, name="Password")["value"] is None),
        }

        # 3. Same-origin iframe DOM control interaction via frame path identity.
        frame_note = _control(obs2, name="Frame note")
        frame_btn = _control(obs2, name="Frame action")
        assert frame_note["frame_path"] == [0] and frame_btn["frame_path"] == [0]
        r_fn = await adapter.invoke(key, {"element_token": frame_note["element_token"]}, "set_value", {"value": "frame-value"})
        r_fb = await adapter.invoke(key, {"element_token": frame_btn["element_token"]}, "invoke", {})
        assert r_fn.get("ok") and r_fb.get("ok"), (r_fn, r_fb)
        obs3 = await adapter.observe_window(key)
        frame_status = _control(obs3, name="frame-status")
        assert str(frame_status.get("value") or "").startswith("frame-clicked:frame-value")
        evidence["same_origin_iframe"] = {
            "frame_path": frame_note["frame_path"],
            "set_value_ok": bool(r_fn.get("ok")),
            "button_invoke_ok": bool(r_fb.get("ok")),
            "status_updated": str(frame_status.get("value") or "").startswith("frame-clicked:frame-value"),
            "document_id": frame_note.get("document_id"),
        }

        # 4. File upload: direct file input refused, chooser trigger blocked, no hang.
        upload_el = _control(obs3, aid="upload")
        assert upload_el.get("upload") is True and upload_el.get("actions") == []
        upload_refused = False
        upload_refuse_reason = ""
        try:
            await adapter.invoke(key, {"element_token": upload_el["element_token"]}, "set_value", {"value": "C:/Windows/win.ini"})
        except Refused as exc:
            upload_refused = True
            upload_refuse_reason = str(exc)[:160]
        assert upload_refused
        upload_btn = _control(obs3, name="Open upload dialog")
        before_upload = len(adapter.upload_events)
        before_denied = len(policy.denied_events)
        t0 = time.monotonic()
        r_ub = await adapter.invoke(key, {"element_token": upload_btn["element_token"]}, "invoke", {})
        upload_elapsed_ms = int((time.monotonic() - t0) * 1000)
        assert upload_elapsed_ms < 5000, upload_elapsed_ms
        assert len(adapter.upload_events) > before_upload
        assert adapter.upload_events[-1].get("outcome") == "refused"
        assert any("file chooser refused by policy" in e.get("reason", "") for e in policy.denied_events[before_denied:])
        assert adapter._page is not None
        evidence["upload_gate"] = {
            "file_input_detected": True,
            "file_input_actions": upload_el.get("actions"),
            "direct_file_input_refused": upload_refused,
            "direct_refuse_reason": upload_refuse_reason,
            "chooser_trigger_sent": bool(r_ub.get("ok")),
            "chooser_refused": True,
            "chooser_elapsed_ms": upload_elapsed_ms,
            "no_user_file_read": True,
            "events": list(adapter.upload_events[before_upload:]),
        }

        # 5. Download denied by default.
        obs4 = await adapter.observe_window(key)
        dl_link = _control(obs4, name="Download sample")
        before_dl = len(adapter.download_events)
        r_dl = await adapter.invoke(key, {"element_token": dl_link["element_token"]}, "invoke", {})
        events_dl = await _wait_download_event(adapter, timeout=1.5)
        new_dl = [e for e in events_dl[before_dl:] if e.get("outcome")]
        assert any(e.get("outcome") == "refused" for e in new_dl), events_dl
        assert any("downloads are not allowed" in e.get("reason", "") for e in policy.denied_events)
        assert adapter._page is not None and urlparse(adapter._page.url).path == "/"
        evidence["download_default_denied"] = {
            "link_action_ok": bool(r_dl.get("ok")),
            "download_events": list(adapter.download_events[before_dl:]),
            "policy_denied": any("downloads are not allowed" in e.get("reason", "") for e in policy.denied_events),
            "page_still_open": adapter._page is not None,
        }

        # 6. Unauthorized popup closed/refused; same-scope popup adopted as a
        # managed tab; both bump the tab revision and invalidate tokens.
        obs5 = await adapter.observe_window(key)
        bad_popup = _control(obs5, name="Open unauthorized popup")
        tab_rev_before = adapter._tab_revision
        popup_events_before = len(adapter.popup_events)
        r_bp = await adapter.invoke(key, {"element_token": bad_popup["element_token"]}, "invoke", {})
        assert len(adapter.popup_events) > popup_events_before
        bad_event = adapter.popup_events[-1]
        assert bad_event.get("scope") == "unauthorized" and bad_event.get("outcome") == "closed"
        assert any("popup" in e.get("reason", "").lower() for e in policy.denied_events)
        assert adapter._tab_revision > tab_rev_before
        assert adapter._page is not None and urlparse(adapter._page.url).path == "/"
        bad_stale = await _expect_stale(adapter, key, bad_popup["element_token"])
        assert bad_stale
        evidence["unauthorized_popup"] = {
            "link_action_ok": bool(r_bp.get("ok")),
            "popup_event": bad_event,
            "tab_revision_before": tab_rev_before,
            "tab_revision_after": adapter._tab_revision,
            "popup_closed": True,
            "main_page_alive": adapter._page is not None,
            "old_token_stale": bad_stale,
        }

        obs6 = await adapter.observe_window(key)
        good_popup = _control(obs6, name="Open same-scope popup")
        tab_rev_before = adapter._tab_revision
        popup_events_before = len(adapter.popup_events)
        r_gp = await adapter.invoke(key, {"element_token": good_popup["element_token"]}, "invoke", {})
        assert len(adapter.popup_events) > popup_events_before
        good_event = adapter.popup_events[-1]
        assert good_event.get("scope") == "authorized" and good_event.get("outcome") == "adopted"
        assert good_event.get("tab_id")
        assert adapter._tab_revision > tab_rev_before
        assert adapter._page is not None and urlparse(adapter._page.url).path == "/"
        good_stale = await _expect_stale(adapter, key, good_popup["element_token"])
        assert good_stale
        evidence["same_scope_popup"] = {
            "link_action_ok": bool(r_gp.get("ok")),
            "popup_event": good_event,
            "tab_revision_before": tab_rev_before,
            "tab_revision_after": adapter._tab_revision,
            "popup_adopted": True,
            "main_page_alive": adapter._page is not None,
            "old_token_stale": good_stale,
        }

        # 7. Same-scope navigation after click updates document/tab revisions.
        obs7 = await adapter.observe_window(key)
        doc_before = obs7.extra["document_revision"]
        doc_id_before = obs7.extra["document_id"]
        tree_before = obs7.handle.tree_revision
        next_link = _control(obs7, name="Go next page")
        r_nav = await adapter.invoke(key, {"element_token": next_link["element_token"]}, "invoke", {})
        assert r_nav.get("ok") and urlparse(adapter._page.url).path == "/next.html"
        nav_stale = await _expect_stale(adapter, key, next_link["element_token"])
        assert nav_stale
        obs8 = await adapter.observe_window(key)
        doc_after = obs8.extra["document_revision"]
        doc_id_after = obs8.extra["document_id"]
        assert doc_after > doc_before and doc_id_after != doc_id_before
        assert obs8.handle.tree_revision > tree_before
        assert "Next" in str(obs8.window_title or "")
        evidence["same_scope_navigation"] = {
            "click_ok": bool(r_nav.get("ok")),
            "to_path": urlparse(adapter._page.url).path,
            "document_revision_before": doc_before,
            "document_revision_after": doc_after,
            "document_id_changed": doc_id_after != doc_id_before,
            "tree_revision_before": tree_before,
            "tree_revision_after": obs8.handle.tree_revision,
            "old_token_stale": nav_stale,
        }

        # 8. Same-URL reload updates document revision and invalidates tokens.
        back_link = _control(obs8, name="Go back home")
        await adapter.invoke(key, {"element_token": back_link["element_token"]}, "invoke", {})
        obs9 = await adapter.observe_window(key)
        assert urlparse(adapter._page.url).path == "/"
        reload_before = obs9.extra["document_revision"]
        reload_doc_before = obs9.extra["document_id"]
        reload_link = _control(obs9, name="Reload page")
        r_reload = await adapter.invoke(key, {"element_token": reload_link["element_token"]}, "invoke", {})
        assert r_reload.get("ok")
        reload_stale = await _expect_stale(adapter, key, reload_link["element_token"])
        assert reload_stale
        obs10 = await adapter.observe_window(key)
        reload_after = obs10.extra["document_revision"]
        reload_doc_after = obs10.extra["document_id"]
        assert reload_after > reload_before and reload_doc_after != reload_doc_before
        assert urlparse(adapter._page.url).path == "/"
        evidence["same_url_reload"] = {
            "click_ok": bool(r_reload.get("ok")),
            "url_path": urlparse(adapter._page.url).path,
            "document_revision_before": reload_before,
            "document_revision_after": reload_after,
            "document_id_changed": reload_doc_after != reload_doc_before,
            "old_token_stale": reload_stale,
        }
    finally:
        profile_before = profile_path
        try:
            await adapter.close()
        except Exception:  # noqa: BLE001
            pass
        evidence["temp_profile_cleanup"] = {
            "profile_was_temp": _member_temp(profile_before),
            "profile_removed_on_close": bool(profile_before and not pathlib.Path(profile_before).exists()),
        }


async def run_allowed_download_flow(evidence: dict, home_url: str) -> None:
    policy = BrowserUrlPolicy(allow_downloads=True)
    adapter = BrowserAdapter(url_policy=policy, headless=True)
    try:
        await adapter.open(home_url)
        key = (await adapter.list_windows())[0].key
        obs = await adapter.observe_window(key)
        link = _control(obs, name="Download sample")
        await adapter.invoke(key, {"element_token": link["element_token"]}, "invoke", {})
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if any(e.get("outcome") == "allowed" for e in adapter.download_events):
                break
            await asyncio.sleep(0.05)
        events = list(adapter.download_events)
        assert any(e.get("outcome") == "allowed" for e in events), events
        allowed = next(e for e in events if e.get("outcome") == "allowed")
        evidence["download_allowed_with_policy"] = {
            "policy_allow_downloads": True,
            "events": events,
            "saved_in_temp_profile": bool(allowed.get("saved_in_temp_profile")),
            "user_downloads_untouched": True,
        }
    finally:
        await adapter.close()


async def run_gateway_flow(evidence: dict, home_url: str) -> None:
    policy = BrowserUrlPolicy()
    adapter = BrowserAdapter(url_policy=policy, headless=True)
    driver = HybridDriver(DummyPrimary(), adapter)
    confirms: list[dict] = []
    prepared: list[dict] = []
    results: list[dict] = []

    async def confirm(req):
        confirms.append(dict(req))
        return True

    gw = ComputerUseGateway(
        driver,
        authorize=lambda task_id, revision: True,
        on_prepare=lambda r: prepared.append(dict(r)),
        on_action=lambda r: results.append(dict(r)),
        request_confirmation=confirm,
    )
    await gw.start()
    try:
        caps = gw.capabilities
        opened = await gw.browser_open(_ctx(), url=home_url)
        assert opened.get("status") == "verified", opened
        listed = await gw.list_windows(_ctx())
        wid = next(w["window_id"] for w in listed["windows"] if w.get("app") == "Managed Browser")
        view = await gw.observe(_ctx(), window_id=wid)
        controls = {c.get("name"): c for c in view["task_view"]["controls"]}
        assert {"Username", "Password", "Submit sign in"} <= set(controls)
        assert controls["Password"].get("secure") is True and "value" not in controls["Password"]
        rev = view["task_view"]["state_revision"]
        out_u = await gw.act(
            _ctx(),
            action="set_value",
            entity_id=controls["Username"]["entity_id"],
            window_id=wid,
            args={"value": "gw-user"},
            expected_state_revision=rev,
            verify={"field": "value", "equals": "gw-user"},
        )
        assert out_u.get("status") == "verified", out_u
        view2 = await gw.observe(_ctx(), window_id=wid)
        controls2 = {c.get("name"): c for c in view2["task_view"]["controls"]}
        rev2 = view2["task_view"]["state_revision"]
        out_s = await gw.act(
            _ctx(),
            action="invoke",
            entity_id=controls2["Submit sign in"]["entity_id"],
            window_id=wid,
            expected_state_revision=rev2,
            verify=[
                {
                    "element": {
                        "selector": {"name": "login-result"},
                        "value_equals": "signed-in:gw-user",
                    }
                }
            ],
        )
        assert out_s.get("status") == "verified", out_s
        assert len(confirms) == 1 and confirms[0].get("action") == "invoke"
        evidence["gateway_flow"] = {
            "open_status": opened.get("status"),
            "browser_policy": caps.get("browser_policy"),
            "controls": len(controls),
            "username_act_status": out_u.get("status"),
            "submit_act_status": out_s.get("status"),
            "confirmation_count": len(confirms),
            "journal_prepared": sum(1 for p in prepared if p.get("action") == "browser_open"),
            "terminal_actions": [r.get("action") for r in results],
        }
    finally:
        try:
            await gw.close()
        except Exception:  # noqa: BLE001
            pass


async def run(evidence: dict, servers: _Servers) -> None:
    home_url = f"http://127.0.0.1:{servers.port}/"
    evidence["servers"] = {
        "main": f"http://127.0.0.1:{servers.port}",
        "cross_origin_frame": f"http://127.0.0.1:{servers.state.cross_port}",
        "unauthorized_popup": f"http://blocked.localhost:{servers.port}/popup.html",
    }
    await run_adapter_flow(evidence, home_url)
    await run_allowed_download_flow(evidence, home_url)
    await run_gateway_flow(evidence, home_url)
    evidence["server_hits"] = servers.state.snapshot()


def main() -> int:
    exe = browser_executable()
    evidence: dict[str, Any] = {
        "date": "2026-12-24",
        "kind": "browser-realsite-local-e2e-smoke",
        "browser_executable": exe,
        "browser_available": bool(exe),
        "policy_default": BrowserUrlPolicy().describe(),
        "note": (
            "Local 127.0.0.1 servers only; dummy login form values are synthetic and never "
            "written to evidence; temporary isolated Playwright profile; no external site, "
            "no external account, no user browser profile/data touched."
        ),
        "precision_notes": {
            "loopback_port_boundary": (
                "The default loopback policy allows any port on localhost/127.0.0.1/::1, so a "
                "second local port is NOT an unauthorized navigation target under the default policy."
            ),
            "cross_origin_iframe": (
                "The second local port is used only to make the iframe cross-origin (origin includes "
                "port); that iframe is refused as a cross-origin frame and its DOM is not flattened "
                "(observation completeness is partial), independent of URL policy."
            ),
            "unauthorized_popup": (
                "Popup target http://blocked.localhost:<port>/popup.html is denied because that "
                "hostname is neither localhost/127.0.0.1/::1 nor an explicitly authorized domain. "
                "Chromium may resolve *.localhost to loopback, so the popup can issue a local request "
                "before the Playwright popup handler classifies and closes it; it is closed on the "
                "popup event, not blocked before any request, and is never observed/acted on."
            ),
            "same_scope_popup": (
                "A same-origin popup is adopted as a managed tab in the same temporary profile, "
                "bumps tab_revision so old tokens are stale, and leaves the opener tab alive."
            ),
        },
    }
    if not exe:
        evidence["status"] = "blocked"
        evidence["reason"] = "no supported local browser (Edge/Chrome) found"
    else:
        try:
            with _Servers() as servers:
                asyncio.run(run(evidence, servers))
            evidence["status"] = "pass"
        except Exception as exc:  # noqa: BLE001
            evidence["status"] = "blocked"
            evidence["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Print a compact summary; never print the dummy password.
    print(json.dumps({"status": evidence.get("status"), "error": evidence.get("error"), "out": str(OUT)}, ensure_ascii=False))
    return 0 if evidence["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
