"""V3 WP4 authorized-domain browser policy tests (policy/unit only; no real
external website is opened and no user profile is touched)."""

from __future__ import annotations

import asyncio
import json

import pytest

from freefall.computer_use.contracts import InvalidArguments, Refused, StaleState, WindowKey
from freefall.computer_use.drivers.browser import (
    BrowserAdapter,
    BrowserUrlPolicy,
    browser_policy_from_config,
    validate_loopback_url,
)


def test_default_policy_stays_loopback_only():
    p = BrowserUrlPolicy()
    assert p.check_url("http://127.0.0.1:8000/form.html").endswith("/form.html")
    assert p.check_url("http://localhost:8000/") == "http://localhost:8000/"
    assert p.check_url("https://[::1]:8443/x") == "https://[::1]:8443/x"
    with pytest.raises(Refused):
        p.check_url("https://example.com/")
    with pytest.raises(Refused):
        p.check_url("https://example.com/")
    assert len(p.denied_events) >= 1


def test_explicit_domains_allow_exact_hosts_and_subdomain_rule_is_opt_in():
    p = BrowserUrlPolicy(authorized_domains=["Example.COM", "docs.example.org"])
    assert p.check_url("https://example.com/a?b=1") == "https://example.com/a?b=1"
    assert p.check_url("http://docs.example.org/page") == "http://docs.example.org/page"
    with pytest.raises(Refused):
        p.check_url("https://sub.example.com/")  # subdomains not authorized by default
    with pytest.raises(Refused):
        p.check_url("https://example.com.evil.test/")
    with pytest.raises(Refused):
        p.check_url("https://evil-example.com/")
    p2 = BrowserUrlPolicy(authorized_domains=["example.com"], include_subdomains=True)
    assert p2.check_url("https://docs.example.com/x").startswith("https://docs.example.com/")
    with pytest.raises(Refused):
        p2.check_url("https://notexample.com/")
    with pytest.raises(InvalidArguments):
        BrowserUrlPolicy(authorized_domains=["*.example.com"])
    with pytest.raises(InvalidArguments):
        BrowserUrlPolicy(authorized_domains=["https://example.com"])
    with pytest.raises(InvalidArguments):
        BrowserUrlPolicy(authorized_domains=["example.com:443"])
    with pytest.raises(InvalidArguments):
        BrowserUrlPolicy.from_config({"authorized_domains": ["example.com"], "wildcard": True})


def test_policy_blocks_credentials_private_ips_file_and_bad_schemes():
    p = BrowserUrlPolicy(authorized_domains=["example.com", "10.0.0.5"])
    for bad in (
        "https://user:pass@example.com/",
        "http://10.0.0.5/",
        "http://192.168.1.10/",
        "http://169.254.169.254/latest/meta-data",
        "file:///C:/Windows/win.ini",
        "ftp://example.com/",
        "javascript:alert(1)",
        "https://example.com:99999/",
        "not a url",
    ):
        with pytest.raises((Refused, InvalidArguments)):
            p.check_url(bad)
    p2 = BrowserUrlPolicy(allow_file_urls=True)
    assert p2.check_url("file:///tmp/test.html") == "file:///tmp/test.html"
    p3 = BrowserUrlPolicy(allow_loopback=False)
    with pytest.raises(Refused):
        p3.check_url("http://127.0.0.1:8000/")


def test_navigation_and_download_policy_are_rechecked():
    p = BrowserUrlPolicy(authorized_domains=["example.com"])
    assert p.check_navigation("https://example.com/", "https://example.com/next")
    with pytest.raises(Refused):
        p.check_navigation("https://example.com/", "https://evil.test/")
    with pytest.raises(Refused):
        p.check_download("https://example.com/file.zip")
    p2 = BrowserUrlPolicy(authorized_domains=["example.com"], allow_downloads=True)
    p2.check_download("https://example.com/file.zip")
    # With downloads allowed, the download URL still has to satisfy the URL policy.
    with pytest.raises(Refused):
        p2.check_download("https://evil.test/file.zip")
    with pytest.raises(Refused):
        p2.check_download("file:///C:/Windows/win.ini")
    p2b = BrowserUrlPolicy(authorized_domains=["example.com"], allow_downloads=True, allow_loopback=False)
    with pytest.raises(Refused):
        p2b.check_download("http://127.0.0.1:8000/file.zip")
    d = p2.describe()
    assert d["authorized_domains"] == ["example.com"] and d["allow_downloads"] is True
    # The default loopback policy allows loopback downloads only when enabled.
    p3 = BrowserUrlPolicy(allow_downloads=True)
    p3.check_download("http://127.0.0.1:8000/file.txt")
    with pytest.raises(Refused):
        p3.check_download("https://example.com/file.txt")
    with pytest.raises(Refused):
        p3.check_download("")


def test_browser_adapter_validates_with_its_policy_and_default_preserves_v2():
    default = BrowserAdapter()
    assert default.validate_url("http://127.0.0.1:8000/ok") == "http://127.0.0.1:8000/ok"
    with pytest.raises(Refused):
        default.validate_url("https://example.com/")
    scoped = BrowserAdapter(url_policy=BrowserUrlPolicy.from_config({"authorized_domains": ["example.com"]}))
    assert scoped.validate_url("https://example.com/page").startswith("https://example.com/")
    assert scoped.url_policy.describe()["authorized_domains"] == ["example.com"]
    # validate_loopback_url is unchanged for legacy callers.
    assert validate_loopback_url("http://localhost:9/") == "http://localhost:9/"
    with pytest.raises(Refused):
        validate_loopback_url("https://example.com/")


def test_user_browser_policy_config_from_data_dir_and_env_file(tmp_path):
    # Default (no file): loopback only.
    p = browser_policy_from_config(tmp_path, env={})
    assert p.describe()["authorized_domains"] == [] and p.allow_loopback is True
    with pytest.raises(Refused):
        p.check_url("https://example.com/")
    # <data_dir>/browser-policy.json is explicit local user configuration.
    cfg = tmp_path / "browser-policy.json"
    cfg.write_text(json.dumps({"authorized_domains": ["example.com"], "allow_downloads": True}), encoding="utf-8")
    p2 = browser_policy_from_config(tmp_path, env={})
    assert p2.check_url("https://example.com/page").startswith("https://example.com/")
    assert p2.describe()["allow_downloads"] is True
    p2.check_download("https://example.com/file.zip")
    # AIVELA_BROWSER_POLICY_FILE overrides the data_dir file.
    alt = tmp_path / "alt-policy.json"
    alt.write_text(json.dumps({"authorized_domains": ["docs.example.org"], "allow_loopback": False}), encoding="utf-8")
    p3 = browser_policy_from_config(tmp_path, env={"AIVELA_BROWSER_POLICY_FILE": str(alt)})
    assert p3.describe() == {
        "authorized_domains": ["docs.example.org"], "allow_loopback": False,
        "include_subdomains": False, "allow_downloads": False, "allow_file_urls": False,
    }
    with pytest.raises(Refused):
        p3.check_url("http://127.0.0.1:8000/")
    # Desktop settings pass the exact domain list through the environment;
    # a present-but-empty value overrides the data_dir file (loopback only).
    p4 = browser_policy_from_config(
        tmp_path, env={"AIVELA_BROWSER_AUTHORIZED_DOMAINS": " Example.COM , docs.example.org ,"},
    )
    assert p4.describe()["authorized_domains"] == ["docs.example.org", "example.com"]
    assert p4.check_url("https://example.com/x").startswith("https://example.com/")
    with pytest.raises(Refused):
        p4.check_url("https://example.net/")
    p5 = browser_policy_from_config(tmp_path, env={"AIVELA_BROWSER_AUTHORIZED_DOMAINS": ""})
    assert p5.describe()["authorized_domains"] == []
    with pytest.raises(Refused):
        p5.check_url("https://example.com/")
    with pytest.raises(InvalidArguments):
        browser_policy_from_config(tmp_path, env={"AIVELA_BROWSER_AUTHORIZED_DOMAINS": "*.example.com"})
    # Explicit but broken policy fails loudly; it never degrades into authorization.
    for bad in (
        "{not json",
        json.dumps(["example.com"]),
        json.dumps({"authorized_domains": ["*.example.com"]}),
        json.dumps({"authorized_domains": ["example.com"], "wildcard": True}),
    ):
        bad_path = tmp_path / "bad.json"
        bad_path.write_text(bad, encoding="utf-8")
        with pytest.raises(InvalidArguments):
            browser_policy_from_config(tmp_path, env={"AIVELA_BROWSER_POLICY_FILE": str(bad_path)})
    with pytest.raises(InvalidArguments):
        browser_policy_from_config(tmp_path, env={"AIVELA_BROWSER_POLICY_FILE": str(tmp_path / "missing.json")})
    (tmp_path / "big.json").write_text(" " * (17 * 1024), encoding="utf-8")
    with pytest.raises(InvalidArguments):
        browser_policy_from_config(tmp_path, env={"AIVELA_BROWSER_POLICY_FILE": str(tmp_path / "big.json")})


class _FakeLocator:
    def __init__(self, page):
        self.page = page

    async def click(self, timeout=0):
        if self.page.next_url is not None:
            self.page.url = self.page.next_url
        if self.page.next_doc_id is not None:
            self.page.doc_id = self.page.next_doc_id

    async def fill(self, value, timeout=0):
        pass

    async def select_option(self, value, timeout=0):
        pass

    def nth(self, index):
        return self


class _FakePage:
    def __init__(self, url="https://example.com/start", next_url=None, doc_id="doc-1", next_doc_id=None):
        self.url = url
        self.next_url = next_url
        self.doc_id = doc_id
        self.next_doc_id = next_doc_id
        self.frame_doc_id = "doc-frame-1"
        self.frame_url = "https://example.com/frame"
        self.elements: list[dict] = []
        self.closed = False
        self.listeners: dict[str, list] = {}

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True

    def locator(self, selector):
        return _FakeLocator(self)

    async def title(self):
        return "Fake"

    async def wait_for_load_state(self, state, timeout=0):
        pass

    async def wait_for_timeout(self, ms):
        pass

    def _frames(self):
        return [
            {"frame_path": [], "url": self.url, "doc_id": self.doc_id},
            {"frame_path": [0], "url": self.frame_url, "doc_id": self.frame_doc_id},
        ]

    async def evaluate(self, script, arg=None):
        base = {
            "url": self.url,
            "title": "Fake",
            "doc_id": self.doc_id,
            "frames": self._frames(),
            "blocked_frames": [],
        }
        if arg is None:
            return base
        base["elements"] = list(self.elements)
        return base


_KEY = WindowKey(platform="browser", desktop_session="1", pid=0, process_start="p",
                 native_window_id="managed-page-1", lifecycle=1)


def _bind_token(adapter, page, *, url=None, doc_id=None, frame_path=None, doc_revision=None):
    url = url or page.url
    doc_id = doc_id or page.doc_id
    adapter._document_id = doc_id
    adapter._document_revision = doc_revision if doc_revision is not None else adapter._document_revision + 1
    adapter._last_doc_url = url
    adapter._tab_id = adapter._tab_id or "tab-unit"
    token = f"tok-{len(adapter._tokens) + 1}"
    adapter._tokens[token] = {
        "page": page,
        "tab_id": adapter._tab_id,
        "tab_revision": adapter._tab_revision,
        "document_id": doc_id,
        "document_revision": adapter._document_revision,
        "frame_path": list(frame_path or []),
        "frame_doc_id": page.frame_doc_id if frame_path else doc_id,
        "index": 0,
        "role": "Button",
        "name": "Go",
        "automation_id": "",
        "input_type": "",
        "upload": False,
        "url": url,
    }
    return token


def test_navigation_after_action_leaves_scope_resets_session_and_stays_in_scope_updates_url():
    policy = BrowserUrlPolicy(authorized_domains=["example.com"])

    async def go():
        adapter = BrowserAdapter(url_policy=policy, executable_path="x")
        adapter._page = _FakePage("https://example.com/start", "https://iana.org/help")
        adapter._key = _KEY
        adapter._last_url = "https://example.com/start"
        tok = _bind_token(adapter, adapter._page)
        with pytest.raises(Refused):
            await adapter.invoke(_KEY, {"element_token": tok}, "click", {})
        # Whole temporary session dropped: page unreachable, denied event recorded.
        assert adapter._page is None and adapter._key is None and adapter._tokens == {}
        assert any("navigation left the authorized browser scope" in e["reason"] for e in policy.denied_events)
        # A same-domain navigation is allowed, updates the last url and
        # invalidates the old element token (document changed).
        adapter2 = BrowserAdapter(url_policy=policy, executable_path="x")
        adapter2._page = _FakePage("https://example.com/start", "https://example.com/next?x=1",
                                   doc_id="doc-1", next_doc_id="doc-2")
        adapter2._key = _KEY
        adapter2._last_url = "https://example.com/start"
        tok2 = _bind_token(adapter2, adapter2._page)
        out = await adapter2.invoke(_KEY, {"element_token": tok2}, "click", {})
        assert out["ok"] is True and adapter2._last_url == "https://example.com/next?x=1"
        assert adapter2._page is not None
        with pytest.raises(StaleState):
            await adapter2.invoke(_KEY, {"element_token": tok2}, "click", {})

    asyncio.run(go())


def test_observation_exposes_document_tab_and_frame_identity_and_invalidates_tokens():
    policy = BrowserUrlPolicy(authorized_domains=["example.com"])

    async def go():
        adapter = BrowserAdapter(url_policy=policy, executable_path="x")
        page = _FakePage("https://example.com/start", doc_id="doc-main-1")
        page.elements = [
            {
                "index": 0, "role": "Button", "name": "Go", "automation_id": "go",
                "frame_path": [], "frame_url": page.url, "doc_id": "doc-main-1",
                "actions": ["invoke"], "secure": False, "value": None, "checked": None,
                "enabled": True, "frame": [0, 0, 10, 10], "inputType": "", "upload": False,
            },
            {
                "index": 0, "role": "Edit", "name": "Frame note", "automation_id": "frame-note",
                "frame_path": [0], "frame_url": page.frame_url, "doc_id": "doc-frame-1",
                "actions": ["set_value", "type_text"], "secure": False, "value": "x",
                "checked": None, "enabled": True, "frame": [0, 0, 20, 20], "inputType": "", "upload": False,
            },
        ]
        adapter._page = page
        adapter._key = _KEY
        adapter._tab_id = "tab-unit"
        adapter._last_url = page.url
        obs = await adapter.observe_window(_KEY)
        assert obs.complete
        extra = obs.extra
        assert extra["tab_id"] == "tab-unit" and extra["tab_revision"] == 0
        assert extra["document_id"] == "doc-main-1" and extra["document_revision"] == 1
        assert [f["frame_path"] for f in extra["frames"]] == [[], [0]]
        frame_el = next(e for e in obs.elements if e["name"] == "Frame note")
        assert frame_el["frame_path"] == [0] and frame_el["document_id"] == "doc-frame-1"
        main_el = next(e for e in obs.elements if e["name"] == "Go")
        main_token = main_el["element_token"]
        rev1 = obs.handle.tree_revision

        # Reload of the same URL gives a new document id -> tokens stale.
        page.doc_id = "doc-main-2"
        with pytest.raises(StaleState):
            await adapter.invoke(_KEY, {"element_token": main_token}, "click", {})
        obs2 = await adapter.observe_window(_KEY)
        assert obs2.extra["document_revision"] > extra["document_revision"]
        assert obs2.handle.tree_revision > rev1
        assert obs2.extra["document_id"] == "doc-main-2"

        # Same-origin frame reload only changes the frame document id ->
        # frame-bound token is stale, main token survives until re-observe.
        frame_el2 = next(e for e in obs2.elements if e["name"] == "Frame note")
        frame_token2 = frame_el2["element_token"]
        page.frame_doc_id = "doc-frame-2"
        with pytest.raises(StaleState):
            await adapter.invoke(_KEY, {"element_token": frame_token2}, "set_value", {"value": "y"})

        # Tab change (new tab observed / tab revision bump) -> stale.
        obs3 = await adapter.observe_window(_KEY)
        main_el3 = next(e for e in obs3.elements if e["name"] == "Go")
        adapter._tab_revision += 1
        with pytest.raises(StaleState):
            await adapter.invoke(_KEY, {"element_token": main_el3["element_token"]}, "click", {})

    asyncio.run(go())


def test_multitab_adoption_policy_identity_tokens_focus_and_close_unit():
    policy = BrowserUrlPolicy(authorized_domains=["example.com"])

    async def go():
        adapter = BrowserAdapter(url_policy=policy, executable_path="x")
        main_page = _FakePage("https://example.com/start", doc_id="doc-main")
        adapter._page = main_page
        adapter._key = _KEY
        adapter._tab_id = "tab-main"
        adapter._last_url = main_page.url
        obs = await adapter.observe_window(_KEY)
        assert obs.extra["tab_id"] == "tab-main"
        assert obs.extra["document_revision"] == 1
        main_token = _bind_token(adapter, main_page, url=main_page.url, doc_id="doc-main", doc_revision=1)
        main_tab_rev = adapter._tab_revision

        # Authorized same-scope popup/new tab is adopted as its own tab.
        popup_page = _FakePage("https://example.com/popup.html", doc_id="doc-popup")
        await adapter._handle_new_page(popup_page)
        event = adapter.popup_events[-1]
        assert event["scope"] == "authorized" and event["outcome"] == "adopted"
        assert event["tab_id"] and event["tab_id"] != "tab-main"
        assert popup_page.closed is False
        assert adapter._tab_revision > main_tab_rev
        assert adapter._page is main_page  # opener stays active
        with pytest.raises(StaleState):
            await adapter.invoke(_KEY, {"element_token": main_token}, "invoke", {})

        windows = await adapter.list_windows()
        assert len(windows) == 2
        main_win = next(w for w in windows if w.extra["tab_id"] == "tab-main")
        popup_win = next(w for w in windows if w.extra["tab_id"] == event["tab_id"])
        assert main_win.key.key() != popup_win.key.key()
        assert main_win.key.native_window_id == "managed-page-1"
        assert popup_win.key.native_window_id == "managed-page-2"
        assert main_win.extra["active"] is True and popup_win.extra["active"] is False

        popup_obs = await adapter.observe_window(popup_win.key)
        assert popup_obs.extra["tab_id"] == event["tab_id"]
        assert popup_obs.extra["document_id"] == "doc-popup"
        assert popup_obs.extra["document_revision"] == 1
        main_obs = await adapter.observe_window(_KEY)
        assert main_obs.extra["tab_id"] == "tab-main"
        assert main_obs.extra["document_id"] == "doc-main"

        popup_tab = adapter._tabs[event["tab_id"]]
        main_token2 = _bind_token(adapter, main_page, url=main_page.url, doc_id="doc-main",
                                  doc_revision=adapter._document_revision)
        popup_token = "tok-popup-unit"
        adapter._tokens[popup_token] = {
            "page": popup_page,
            "tab_id": popup_tab.tab_id,
            "tab_revision": popup_tab.tab_revision,
            "document_id": popup_tab.document_id,
            "document_revision": popup_tab.document_revision,
            "frame_path": [],
            "frame_doc_id": popup_tab.document_id,
            "index": 0,
            "role": "Button",
            "name": "Go",
            "automation_id": "",
            "input_type": "",
            "upload": False,
            "url": popup_page.url,
        }
        # Tokens are bound to one tab/document and never valid on another tab.
        with pytest.raises(StaleState):
            await adapter.invoke(popup_win.key, {"element_token": main_token2}, "invoke", {})
        with pytest.raises(StaleState):
            await adapter.invoke(_KEY, {"element_token": popup_token}, "invoke", {})
        out = await adapter.invoke(popup_win.key, {"element_token": popup_token}, "invoke", {})
        assert out["ok"] is True

        # Focusing/switching tabs is safe; closing a tab removes only that tab.
        focused = await adapter.focus_tab(popup_win.key)
        assert focused["ok"] is True and focused["tab_id"] == popup_tab.tab_id
        assert adapter._page is popup_page and adapter._tab_id == popup_tab.tab_id
        focused = await adapter.focus_tab(_KEY)
        assert focused["ok"] is True and adapter._page is main_page
        closed = await adapter.close_tab(popup_win.key)
        assert closed["ok"] is True and closed["remaining_tabs"] == 1
        assert closed["active_tab_id"] == "tab-main"
        assert popup_page.closed is True
        assert len(await adapter.list_windows()) == 1
        dead = await adapter.observe_window(popup_win.key)
        assert dead.completeness == "unavailable"
        assert (await adapter.focus_tab(popup_win.key))["ok"] is False
        refused = await adapter.invoke(popup_win.key, {"element_token": popup_token}, "invoke", {})
        assert refused["ok"] is False and refused["status"] == "refused"

        # Unauthorized new tab (outside exact authorized domain) is refused
        # and closed; existing tabs bump revision and stay alive.
        main_rev_before = adapter._tab_revision
        main_obs2 = await adapter.observe_window(_KEY)
        assert main_obs2.extra["tab_id"] == "tab-main"
        bad_page = _FakePage("https://evil.test/popup.html", doc_id="doc-evil")
        await adapter._handle_new_page(bad_page)
        bad_event = adapter.popup_events[-1]
        assert bad_event["scope"] == "unauthorized" and bad_event["outcome"] == "closed"
        assert bad_page.closed is True
        assert any("popup" in e["reason"].lower() for e in policy.denied_events)
        assert adapter._tab_revision > main_rev_before
        assert len(await adapter.list_windows()) == 1
        assert adapter._page is main_page
        # Subdomains are not authorized by default either.
        sub_page = _FakePage("https://sub.example.com/popup.html", doc_id="doc-sub")
        await adapter._handle_new_page(sub_page)
        assert adapter.popup_events[-1]["scope"] == "unauthorized"
        assert sub_page.closed is True
        assert len(await adapter.list_windows()) == 1

    asyncio.run(go())
