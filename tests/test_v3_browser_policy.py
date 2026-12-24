"""V3 WP4 authorized-domain browser policy tests (policy/unit only; no real
external website is opened and no user profile is touched)."""

from __future__ import annotations

import asyncio
import json

import pytest

from freefall.computer_use.contracts import InvalidArguments, Refused, WindowKey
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
    d = p2.describe()
    assert d["authorized_domains"] == ["example.com"] and d["allow_downloads"] is True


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
        self.page.url = self.page.next_url

    async def fill(self, value, timeout=0):
        pass

    async def select_option(self, value, timeout=0):
        pass

    def nth(self, index):
        return self


class _FakePage:
    def __init__(self, url, next_url):
        self.url = url
        self.next_url = next_url

    def locator(self, selector):
        return _FakeLocator(self)

    async def wait_for_load_state(self, state, timeout=0):
        pass

    async def wait_for_timeout(self, ms):
        pass


def test_navigation_after_action_leaves_scope_resets_session_and_stays_in_scope_updates_url():
    policy = BrowserUrlPolicy(authorized_domains=["example.com"])
    key = WindowKey(platform="browser", desktop_session="1", pid=0, process_start="p",
                    native_window_id="managed-page-1", lifecycle=1)

    async def go():
        adapter = BrowserAdapter(url_policy=policy, executable_path="x")
        adapter._page = _FakePage("https://example.com/start", "https://iana.org/help")
        adapter._key = key
        adapter._tokens = {"tok": 0}
        adapter._last_url = "https://example.com/start"
        with pytest.raises(Refused):
            await adapter.invoke(key, {"element_token": "tok"}, "click", {})
        # Whole temporary session dropped: page unreachable, denied event recorded.
        assert adapter._page is None and adapter._key is None and adapter._tokens == {}
        assert any("navigation left the authorized browser scope" in e["reason"] for e in policy.denied_events)
        # A same-domain navigation is allowed and updates the last url.
        adapter2 = BrowserAdapter(url_policy=policy, executable_path="x")
        adapter2._page = _FakePage("https://example.com/start", "https://example.com/next?x=1")
        adapter2._key = key
        adapter2._tokens = {"tok": 0}
        adapter2._last_url = "https://example.com/start"
        out = await adapter2.invoke(key, {"element_token": "tok"}, "click", {})
        assert out["ok"] is True and adapter2._last_url == "https://example.com/next?x=1"
        assert adapter2._page is not None

    asyncio.run(go())
