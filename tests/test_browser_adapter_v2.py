"""V2-R1/R3 managed browser adapter: isolated Playwright page as a virtual
structured window, routed through the same gateway scope, journal, confirmation
and readback machinery (localhost fixture only; no user profile)."""

from __future__ import annotations

import asyncio
import functools
import http.server
import threading

import pytest

pytest.importorskip("playwright")

from freefall.computer_use import ComputerUseGateway, TaskContext
from freefall.computer_use.contracts import DriverCapabilities
from freefall.computer_use.drivers.browser import (
    BrowserAdapter,
    BrowserUrlPolicy,
    HybridDriver,
    browser_executable,
    validate_loopback_url,
)

pytestmark = pytest.mark.skipif(browser_executable() is None, reason="no supported local browser")


HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>V206 Fixture</title></head>
<body>
<form onsubmit="event.preventDefault();
  document.getElementById('result').textContent =
    'submitted:' + document.getElementById('name').value + ':' + document.getElementById('email').value;">
  <label for="name">Name</label><input id="name" name="name">
  <label for="email">Email</label><input id="email" name="email">
  <button type="submit">Submit</button>
</form>
<div id="result" role="status">waiting</div>
</body></html>"""


class DummyPrimary:
    generation = "dummy-primary-gen"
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


def ctx(rev=0):
    return TaskContext(task_id="t1", task_revision=rev, attempt_id="att1", scope_generation=0)


@pytest.fixture(scope="module")
def fixture_url():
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
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/form.html"
    finally:
        server.shutdown()


def test_loopback_url_validation():
    assert validate_loopback_url("http://127.0.0.1:8000/form") == "http://127.0.0.1:8000/form"
    assert validate_loopback_url("http://localhost:8000/") == "http://localhost:8000/"
    assert validate_loopback_url("http://[::1]:8000/x") == "http://[::1]:8000/x"
    from freefall.computer_use.contracts import InvalidArguments, Refused

    with pytest.raises(Refused):
        validate_loopback_url("https://example.com/")
    with pytest.raises(InvalidArguments):
        validate_loopback_url("file:///C:/secret.txt")
    with pytest.raises(InvalidArguments):
        validate_loopback_url("javascript:alert(1)")


def test_gateway_browser_open_fill_submit_with_confirmation_and_readback(fixture_url):
    async def go():
        prepared: list[dict] = []
        results: list[dict] = []
        confirms: list[dict] = []

        async def confirm(req):
            confirms.append(dict(req))
            return True

        browser = BrowserAdapter()
        driver = HybridDriver(DummyPrimary(), browser)
        assert driver.capabilities.browser is True
        gw = ComputerUseGateway(
            driver,
            authorize=lambda task_id, revision: True,
            on_prepare=lambda r: prepared.append(dict(r)),
            on_action=lambda r: results.append(dict(r)),
            request_confirmation=confirm,
        )
        await gw.start()
        try:
            opened = await gw.browser_open(ctx(), url=fixture_url)
            assert opened["status"] == "verified", opened
            assert prepared and prepared[0]["action"] == "browser_open"
            assert any(r["action"] == "browser_open" and r["status"] == "verified" for r in results)
            listed = await gw.list_windows(ctx())
            browser_win = next(w for w in listed["windows"] if w.get("app") == "Managed Browser")
            wid = browser_win["window_id"]

            view = await gw.observe(ctx(), window_id=wid)
            controls = {c["name"]: c for c in view["task_view"]["controls"]}
            assert {"Name", "Email", "Submit"} <= set(controls)
            assert controls["Name"]["role"] == "Edit"
            rev = view["task_view"]["state_revision"]

            out = await gw.act(
                ctx(),
                action="set_value",
                entity_id=controls["Name"]["entity_id"],
                window_id=wid,
                args={"value": "Ada"},
                expected_state_revision=rev,
                verify={"field": "value", "equals": "Ada"},
            )
            assert out["status"] == "verified", out

            view = await gw.observe(ctx(), window_id=wid)
            controls = {c["name"]: c for c in view["task_view"]["controls"]}
            rev = view["task_view"]["state_revision"]
            out = await gw.act(
                ctx(),
                action="set_value",
                entity_id=controls["Email"]["entity_id"],
                window_id=wid,
                args={"value": "ada@example.test"},
                expected_state_revision=rev,
                verify={"field": "value", "equals": "ada@example.test"},
            )
            assert out["status"] == "verified", out

            view = await gw.observe(ctx(), window_id=wid)
            controls = {c["name"]: c for c in view["task_view"]["controls"]}
            rev = view["task_view"]["state_revision"]
            # Submit is sensitive: needs explicit one-time confirmation and is
            # then verified against the page's result text.
            out = await gw.act(
                ctx(),
                action="invoke",
                entity_id=controls["Submit"]["entity_id"],
                window_id=wid,
                expected_state_revision=rev,
                verify=[
                    {
                        "element": {
                            "selector": {"name": "result"},
                            "value_equals": "submitted:Ada:ada@example.test",
                        }
                    }
                ],
            )
            assert out["status"] == "verified", out
            assert len(confirms) == 1 and confirms[0]["action"] == "invoke"
            assert "Submit" in confirms[0]["summary"]
            assert any(r.get("confirmed") is True for r in results)
            # The result text element is readable via the structured state.
            view = await gw.observe(ctx(), window_id=wid)
            result = next(c for c in view["task_view"]["controls"] if c["name"] == "result")
            read = await gw.read(ctx(), entity_id=result["entity_id"], fields=["value"])
            assert "submitted:Ada:ada@example.test" in str(read)
        finally:
            await gw.close()

    asyncio.run(go())


def test_browser_open_respects_window_scope(fixture_url):
    async def go():
        browser = BrowserAdapter()
        driver = HybridDriver(DummyPrimary(), browser)
        gw = ComputerUseGateway(
            driver,
            authorize=lambda task_id, revision: True,
            window_allowed=lambda info: getattr(info.key, "platform", "") != "browser",
        )
        await gw.start()
        try:
            out = await gw.browser_open(ctx(), url=fixture_url)
            assert out["status"] == "refused", out
            assert "outside the authorized scope" in out.get("reason", "")
            listed = await gw.list_windows(ctx())
            assert not any(w.get("app") == "Managed Browser" for w in listed["windows"])
        finally:
            await gw.close()

    asyncio.run(go())


# ---------------------------------------------------------------- V3 WP-B2
HTML_B2_MAIN = """<!doctype html>
<html><head><meta charset="utf-8"><title>B2 Main</title></head>
<body>
<label for="password">Password</label><input id="password" name="password" type="password" value="b2-secret-value">
<iframe id="same" src="/frame.html" width="300" height="120"></iframe>
<iframe id="cross" src="__CROSS__" width="200" height="80"></iframe>
<div id="result" role="status">waiting</div>
</body></html>"""

HTML_B2_FRAME = """<!doctype html>
<html><head><meta charset="utf-8"><title>B2 Frame</title></head>
<body>
<label for="frame-note">Frame note</label><input id="frame-note" name="frame-note">
<button type="button" onclick="document.getElementById('frame-status').textContent='frame:'+document.getElementById('frame-note').value;">Frame action</button>
<div id="frame-status" role="status">idle</div>
</body></html>"""

HTML_B2_CROSS = """<!doctype html>
<html><head><meta charset="utf-8"><title>B2 Cross</title></head>
<body><input id="cross-secret" aria-label="Cross secret"><button id="cross-btn">Cross button</button></body></html>"""

HTML_B2_ACTIONS = """<!doctype html>
<html><head><meta charset="utf-8"><title>B2 Actions</title></head>
<body>
<a href="/next.html">Go next</a>
<a href="/popup.html" target="_blank" rel="noopener">Same popup</a>
<a href="__BAD_POPUP__" target="_blank" rel="noopener">Bad popup</a>
<a href="/download.txt" download>Download</a>
<label for="upload">Upload file</label><input id="upload" type="file">
<button type="button" onclick="document.getElementById('upload').click()">Open chooser</button>
</body></html>"""

HTML_B2_NEXT = """<!doctype html>
<html><head><meta charset="utf-8"><title>B2 Next</title></head>
<body><div role="status">next</div></body></html>"""


@pytest.fixture(scope="module")
def b2_urls():
    import http.server
    import urllib.parse

    state = {"cross_port": 0}

    def handler(kind):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path = urllib.parse.urlparse(self.path).path
                port = self.server.server_address[1]
                if kind == "cross":
                    body = HTML_B2_CROSS if path == "/cross.html" else "not found"
                    code = 200 if path == "/cross.html" else 404
                elif path in ("/", "/main.html"):
                    body = HTML_B2_MAIN.replace("__CROSS__", f"http://127.0.0.1:{state['cross_port']}/cross.html")
                    code = 200
                elif path == "/frame.html":
                    body = HTML_B2_FRAME
                    code = 200
                elif path == "/actions.html":
                    body = HTML_B2_ACTIONS.replace("__BAD_POPUP__", f"http://blocked.localhost:{port}/popup.html")
                    code = 200
                elif path == "/next.html":
                    body = HTML_B2_NEXT
                    code = 200
                elif path == "/popup.html":
                    body = "<!doctype html><title>B2 Popup</title><body>popup</body>"
                    code = 200
                elif path == "/download.txt":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Disposition", 'attachment; filename="b2.txt"')
                    self.end_headers()
                    self.wfile.write(b"b2-download")
                    return
                else:
                    body = "not found"
                    code = 404
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode("utf-8"))

            def log_message(self, *args):
                pass

        return Handler

    cross = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler("cross"))
    state["cross_port"] = cross.server_address[1]
    main = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler("main"))
    threads = [
        threading.Thread(target=cross.serve_forever, daemon=True),
        threading.Thread(target=main.serve_forever, daemon=True),
    ]
    for thread in threads:
        thread.start()
    try:
        base = f"http://127.0.0.1:{main.server_address[1]}"
        yield {"base": base, "main": base + "/main.html", "actions": base + "/actions.html"}
    finally:
        for server in (main, cross):
            server.shutdown()
            server.server_close()


def test_b2_same_origin_iframe_frame_identity_and_cross_origin_refused(b2_urls):
    from freefall.computer_use.contracts import StaleState

    async def go():
        adapter = BrowserAdapter()
        try:
            await adapter.open(b2_urls["main"])
            key = (await adapter.list_windows())[0].key
            obs = await adapter.observe_window(key)
            assert obs.completeness == "partial"
            extra = obs.extra
            assert extra["tab_id"] and extra["document_id"]
            assert extra["document_revision"] >= 1
            assert [f["frame_path"] for f in extra["frames"]] == [[], [0]]
            blocked = extra["blocked_frames"]
            assert blocked and blocked[0]["frame_path"] == [1]
            assert blocked[0]["reason"] == "cross-origin frame refused"
            names = {e["name"] for e in obs.elements}
            assert "Cross secret" not in names and "Cross button" not in names
            pw = next(e for e in obs.elements if e["name"] == "Password")
            assert pw["secure"] is True and pw["value"] is None
            assert "b2-secret-value" not in repr(obs.elements)
            frame_note = next(e for e in obs.elements if e["name"] == "Frame note")
            frame_btn = next(e for e in obs.elements if e["name"] == "Frame action")
            assert frame_note["frame_path"] == [0]
            assert frame_note["document_id"] and frame_note["document_id"] != extra["document_id"]
            out = await adapter.invoke(key, {"element_token": frame_note["element_token"]}, "set_value", {"value": "hello"})
            assert out["ok"]
            out = await adapter.invoke(key, {"element_token": frame_btn["element_token"]}, "invoke", {})
            assert out["ok"]
            obs2 = await adapter.observe_window(key)
            status = next(e for e in obs2.elements if e["name"] == "frame-status")
            assert status["value"] == "frame:hello"
            # Old frame token is invalidated by the fresh observation's token rotation.
            with pytest.raises(StaleState):
                await adapter.invoke(key, {"element_token": frame_note["element_token"]}, "set_value", {"value": "x"})
        finally:
            await adapter.close()

    asyncio.run(go())


def test_b2_popups_download_upload_and_stale_tokens(b2_urls):
    from freefall.computer_use.contracts import Refused, StaleState

    async def go():
        policy = BrowserUrlPolicy()
        adapter = BrowserAdapter(url_policy=policy)
        try:
            await adapter.open(b2_urls["actions"])
            key = (await adapter.list_windows())[0].key
            obs = await adapter.observe_window(key)

            # File input cannot be used; chooser trigger is refused without hanging.
            upload = next(e for e in obs.elements if e.get("automation_id") == "upload")
            assert upload["upload"] is True and upload["actions"] == []
            with pytest.raises(Refused):
                await adapter.invoke(key, {"element_token": upload["element_token"]}, "set_value", {"value": "x"})
            chooser = next(e for e in obs.elements if e["name"] == "Open chooser")
            out = await adapter.invoke(key, {"element_token": chooser["element_token"]}, "invoke", {})
            assert out["ok"]
            assert adapter.upload_events and adapter.upload_events[-1]["outcome"] == "refused"
            assert any("file chooser refused by policy" in e["reason"] for e in policy.denied_events)

            # Downloads denied by default.
            obs = await adapter.observe_window(key)
            dl = next(e for e in obs.elements if e["name"] == "Download")
            await adapter.invoke(key, {"element_token": dl["element_token"]}, "invoke", {})
            assert adapter.download_events and adapter.download_events[-1]["outcome"] == "refused"
            assert any("downloads are not allowed" in e["reason"] for e in policy.denied_events)
            assert adapter._page is not None
            assert adapter._page.url.endswith("/actions.html")

            # Same-scope popup is closed safely; tab revision bumps; tokens stale.
            obs = await adapter.observe_window(key)
            same = next(e for e in obs.elements if e["name"] == "Same popup")
            tab_rev = adapter._tab_revision
            out = await adapter.invoke(key, {"element_token": same["element_token"]}, "invoke", {})
            assert out["ok"]
            assert adapter.popup_events[-1]["scope"] == "authorized"
            assert adapter.popup_events[-1]["outcome"] == "closed"
            assert adapter._tab_revision > tab_rev
            assert adapter._page is not None and adapter._page.url.endswith("/actions.html")
            with pytest.raises(StaleState):
                await adapter.invoke(key, {"element_token": same["element_token"]}, "invoke", {})

            # Unauthorized popup is refused/closed; main page stays alive.
            obs = await adapter.observe_window(key)
            bad = next(e for e in obs.elements if e["name"] == "Bad popup")
            out = await adapter.invoke(key, {"element_token": bad["element_token"]}, "invoke", {})
            assert out["ok"]
            assert adapter.popup_events[-1]["scope"] == "unauthorized"
            assert any("popup" in e["reason"].lower() for e in policy.denied_events)
            assert adapter._page is not None and adapter._page.url.endswith("/actions.html")

            # Same-scope navigation updates document identity and invalidates tokens.
            obs = await adapter.observe_window(key)
            doc_before = obs.extra["document_revision"]
            doc_id_before = obs.extra["document_id"]
            nxt = next(e for e in obs.elements if e["name"] == "Go next")
            out = await adapter.invoke(key, {"element_token": nxt["element_token"]}, "invoke", {})
            assert out["ok"] and adapter._page.url.endswith("/next.html")
            with pytest.raises(StaleState):
                await adapter.invoke(key, {"element_token": nxt["element_token"]}, "invoke", {})
            obs2 = await adapter.observe_window(key)
            assert obs2.extra["document_revision"] > doc_before
            assert obs2.extra["document_id"] != doc_id_before
        finally:
            await adapter.close()

    asyncio.run(go())


