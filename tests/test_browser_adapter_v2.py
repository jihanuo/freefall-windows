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
