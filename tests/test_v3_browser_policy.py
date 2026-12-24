"""V3 WP4 authorized-domain browser policy tests (policy/unit only; no real
external website is opened and no user profile is touched)."""

from __future__ import annotations

import pytest

from freefall.computer_use.contracts import InvalidArguments, Refused
from freefall.computer_use.drivers.browser import (
    BrowserAdapter,
    BrowserUrlPolicy,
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
