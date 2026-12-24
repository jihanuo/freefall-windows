"""Managed, isolated browser adapter for V2-R1/R3 (V206/V207, D09).

Uses the official Playwright package with a *temporary* user-data directory and
the locally installed Microsoft Edge/Chrome executable. It never attaches to
the user's browser profile, cookies or history.

The adapter implements the existing ``ComputerDriver`` port by exposing the
managed page as one virtual window (``WindowKey.platform == "browser"``) whose
DOM controls are mapped to the same structured element contract as UIA
controls. That lets the gateway reuse the existing scope, attempt fencing,
write-ahead journal, confirmation, verification, subscriptions and
annotations without a second execution path.

Only loopback URLs (localhost / 127.0.0.1 / ::1) may be opened. Navigation is
explicit via ``open()``; arbitrary user pages and real accounts are out of
scope for this adapter.
"""

from __future__ import annotations

import asyncio
import importlib.util
import ipaddress
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

from ..contracts import (
    COMPLETE,
    PARTIAL,
    UNAVAILABLE,
    DriverCapabilities,
    DriverUnavailable,
    InvalidArguments,
    Refused,
    SnapshotHandle,
    StaleState,
    WindowInfo,
    WindowKey,
    WindowObservation,
    looks_password_field,
    monotonic_ns,
)

SELECTOR = 'input, textarea, select, button, a, [role="button"], [role="link"], [role="status"], [aria-live], output, [data-testid]'
MAX_BROWSER_ELEMENTS = 400
ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_COLLECT_JS = r"""
(selector) => {
  const ensureDocId = (doc) => {
    try {
      const w = doc.defaultView;
      if (!w) return '';
      if (!w.__aivelaDocId) {
        w.__aivelaDocId = 'doc-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
      }
      return String(w.__aivelaDocId);
    } catch (e) { return ''; }
  };
  const iframeStatus = (doc, rawSrc) => {
    try {
      const abs = new URL(rawSrc || 'about:blank', doc.location.href).href;
      if (abs === 'about:blank' || abs.startsWith('about:')) return { ok: true, abs };
      return { ok: new URL(abs).origin === doc.location.origin, abs };
    } catch (e) { return { ok: false, abs: String(rawSrc || '').slice(0, 200) }; }
  };
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
  };
  const textOf = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const out = [];
  const frames = [];
  const blocked = [];
  const collectDoc = (doc, framePath, depth) => {
    const docId = ensureDocId(doc);
    frames.push({
      frame_path: framePath.slice(),
      url: String(doc.location.href).slice(0, 500),
      doc_id: docId,
      depth: depth,
    });
    const nodes = Array.from(doc.querySelectorAll(selector));
    for (let i = 0; i < nodes.length; i++) {
      const el = nodes[i];
      if (!visible(el)) continue;
      const tag = el.tagName.toLowerCase();
      const type = (el.getAttribute('type') || '').toLowerCase();
      let role = 'Button';
      if (tag === 'input') {
        if (type === 'checkbox') role = 'CheckBox';
        else if (type === 'radio') role = 'RadioButton';
        else if (type === 'button' || type === 'submit' || type === 'reset' || type === 'file') role = 'Button';
        else role = 'Edit';
      } else if (tag === 'textarea') role = 'Edit';
      else if (tag === 'select') role = 'ComboBox';
      else if (tag === 'a') role = 'Link';
      else if (tag === 'output' || el.getAttribute('role') === 'status' || el.hasAttribute('aria-live') || el.hasAttribute('data-testid')) role = 'Text';
      let label = el.getAttribute('aria-label') || '';
      if (!label && el.id) {
        const lab = doc.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (lab) label = textOf(lab);
      }
      if (!label && el.getAttribute('placeholder')) label = el.getAttribute('placeholder');
      if (!label && el.getAttribute('title')) label = el.getAttribute('title');
      if (!label && (role === 'Edit' || role === 'ComboBox')) label = el.getAttribute('name') || '';
      if (!label && role === 'Text') label = el.id || el.getAttribute('data-testid') || el.getAttribute('role') || 'Text';
      if (!label && tag !== 'input') label = textOf(el);
      if (!label && tag === 'input') {
        if (type === 'button' || type === 'submit' || type === 'reset') label = el.value || '';
        else if (type !== 'password') label = el.value || '';
      }
      const r = el.getBoundingClientRect();
      const checked = (type === 'checkbox' || type === 'radio') ? !!el.checked : null;
      const secure = type === 'password' || /password|passcode|secret|密码/i.test(String(label || ''));
      const isUpload = tag === 'input' && type === 'file';
      let value = (role === 'Edit' || role === 'ComboBox') ? String(el.value ?? '')
        : (role === 'Text') ? textOf(el).slice(0, 500)
        : (checked !== null ? (checked ? 'true' : 'false') : null);
      if (secure) value = null;
      out.push({
        index: i,
        tag,
        inputType: type,
        role,
        name: String(label || '').trim().slice(0, 120),
        automation_id: String(el.id || el.getAttribute('name') || el.getAttribute('data-testid') || '').slice(0, 80),
        enabled: !el.disabled,
        value,
        secure,
        checked,
        upload: isUpload,
        frame_path: framePath.slice(),
        frame_url: String(doc.location.href).slice(0, 500),
        doc_id: docId,
        frame: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
        actions: isUpload ? []
          : (role === 'Edit') ? ['set_value', 'type_text']
          : (role === 'ComboBox') ? ['select', 'set_value']
          : (role === 'CheckBox' || role === 'RadioButton') ? ['toggle', 'invoke']
          : (role === 'Text') ? []
          : ['invoke'],
      });
      if (out.length >= 400) return;
    }
    const iframes = Array.from(doc.querySelectorAll('iframe, frame'));
    for (let j = 0; j < iframes.length; j++) {
      const el = iframes[j];
      const srcAttr = el.getAttribute('src') || '';
      const chk = iframeStatus(doc, srcAttr);
      const childPath = framePath.concat([j]);
      if (!chk.ok) {
        blocked.push({ frame_path: childPath, src: String(chk.abs || '').slice(0, 200), reason: 'cross-origin frame refused' });
        continue;
      }
      let childDoc = null;
      try { childDoc = el.contentDocument; } catch (e) { childDoc = null; }
      if (!childDoc) {
        blocked.push({ frame_path: childPath, src: String(chk.abs || '').slice(0, 200), reason: 'frame document inaccessible' });
        continue;
      }
      collectDoc(childDoc, childPath, depth + 1);
      if (out.length >= 400) return;
    }
  };
  collectDoc(document, [], 0);
  return {
    url: location.href,
    title: document.title,
    doc_id: ensureDocId(document),
    frames: frames,
    blocked_frames: blocked,
    elements: out.slice(0, 400),
  };
}
"""

_STATE_JS = r"""
() => {
  const ensureDocId = (doc) => {
    try {
      const w = doc.defaultView;
      if (!w) return '';
      if (!w.__aivelaDocId) {
        w.__aivelaDocId = 'doc-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
      }
      return String(w.__aivelaDocId);
    } catch (e) { return ''; }
  };
  const iframeStatus = (doc, rawSrc) => {
    try {
      const abs = new URL(rawSrc || 'about:blank', doc.location.href).href;
      if (abs === 'about:blank' || abs.startsWith('about:')) return { ok: true, abs };
      return { ok: new URL(abs).origin === doc.location.origin, abs };
    } catch (e) { return { ok: false, abs: String(rawSrc || '').slice(0, 200) }; }
  };
  const frames = [];
  const blocked = [];
  const walk = (doc, framePath) => {
    const docId = ensureDocId(doc);
    frames.push({
      frame_path: framePath.slice(),
      url: String(doc.location.href).slice(0, 500),
      doc_id: docId,
    });
    const iframes = Array.from(doc.querySelectorAll('iframe, frame'));
    for (let j = 0; j < iframes.length; j++) {
      const el = iframes[j];
      const srcAttr = el.getAttribute('src') || '';
      const chk = iframeStatus(doc, srcAttr);
      const childPath = framePath.concat([j]);
      if (!chk.ok) {
        blocked.push({ frame_path: childPath, src: String(chk.abs || '').slice(0, 200), reason: 'cross-origin frame refused' });
        continue;
      }
      let childDoc = null;
      try { childDoc = el.contentDocument; } catch (e) { childDoc = null; }
      if (!childDoc) {
        blocked.push({ frame_path: childPath, src: String(chk.abs || '').slice(0, 200), reason: 'frame document inaccessible' });
        continue;
      }
      walk(childDoc, childPath);
    }
  };
  walk(document, []);
  return {
    url: location.href,
    title: document.title,
    doc_id: frames.length ? String(frames[0].doc_id || '') : '',
    frames: frames,
    blocked_frames: blocked,
  };
}
"""


def browser_executable() -> str | None:
    """A locally installed browser; never a user profile."""
    for name in ("AIVELA_BROWSER_PATH", "FREEFALL_BROWSER_PATH"):
        value = os.environ.get(name)
        if value and Path(value).is_file():
            return value
    candidates = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]
    if sys.platform != "win32":
        candidates.extend(["/usr/bin/microsoft-edge", "/usr/bin/google-chrome", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"])
    else:
        candidates.append(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    for path in candidates:
        if Path(path).is_file():
            return path
    return None


class BrowserUrlPolicy:
    """Explicitly authorized-domain policy for the managed browser (V3 WP4).

    Defaults preserve the V2 rule: loopback test pages only. To open real
    websites the user/maintainer must explicitly authorize exact domains
    (``authorized_domains``); wildcards are rejected. Navigation, redirects,
    popups and downloads are rechecked; private/internal IPs, loopback when not
    allowed, credentials in URLs, local file paths and non-http(s) schemes are
    refused. Page content never grants permission; authorization comes only
    from this trusted policy object (user config).
    """

    def __init__(
        self,
        *,
        authorized_domains: Iterable[str] = (),
        allow_loopback: bool = True,
        include_subdomains: bool = False,
        allow_downloads: bool = False,
        allow_file_urls: bool = False,
    ):
        self.allow_loopback = bool(allow_loopback)
        self.include_subdomains = bool(include_subdomains)
        self.allow_downloads = bool(allow_downloads)
        self.allow_file_urls = bool(allow_file_urls)
        domains: set[str] = set()
        for raw in authorized_domains or ():
            if not isinstance(raw, str):
                raise InvalidArguments("authorized domain entries must be strings")
            d = raw.strip().lower().rstrip(".")
            if not d or "*" in d or "/" in d or ":" in d or " " in d:
                raise InvalidArguments("authorized domains must be exact hostnames (no wildcards, scheme or port)")
            try:
                ipaddress.ip_address(d)
            except ValueError:
                if "." not in d or any(not part or len(part) > 63 for part in d.split(".")):
                    raise InvalidArguments(f"invalid authorized domain: {raw!r}")
            domains.add(d)
        self.authorized_domains = frozenset(domains)
        self.denied_events: list[dict] = []

    @classmethod
    def from_config(cls, value: Any) -> "BrowserUrlPolicy":
        """Build from a settings dict; unknown keys are refused."""
        if value is None:
            return cls()
        if not isinstance(value, dict):
            raise InvalidArguments("browser policy config must be an object")
        allowed = {"authorized_domains", "allow_loopback", "include_subdomains", "allow_downloads", "allow_file_urls"}
        extra = set(value) - allowed
        if extra:
            raise InvalidArguments("browser policy config has unknown keys: " + ", ".join(sorted(extra)))
        return cls(
            authorized_domains=value.get("authorized_domains") or (),
            allow_loopback=bool(value.get("allow_loopback", True)),
            include_subdomains=bool(value.get("include_subdomains", False)),
            allow_downloads=bool(value.get("allow_downloads", False)),
            allow_file_urls=bool(value.get("allow_file_urls", False)),
        )

    def describe(self) -> dict:
        return {
            "authorized_domains": sorted(self.authorized_domains),
            "allow_loopback": self.allow_loopback,
            "include_subdomains": self.include_subdomains,
            "allow_downloads": self.allow_downloads,
            "allow_file_urls": self.allow_file_urls,
        }

    def _deny(self, reason: str, url: str = "") -> Refused:
        self.denied_events.append({"reason": reason[:160], "url": str(url)[:200]})
        return Refused(reason)

    def _host_allowed(self, host: str) -> bool:
        host = host.lower().rstrip(".")
        if host in ("localhost",):
            return self.allow_loopback
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_loopback:
                return self.allow_loopback
            if ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                return False
            return host in self.authorized_domains
        except ValueError:
            pass
        if not self.authorized_domains:
            return False
        if host in self.authorized_domains:
            return True
        if self.include_subdomains:
            return any(host.endswith("." + d) for d in self.authorized_domains)
        return False

    def check_url(self, url: str) -> str:
        """Validate a URL against the trusted policy; returns the trimmed URL."""
        if not isinstance(url, str) or not url.strip() or len(url) > 500:
            raise InvalidArguments("url must be a short http(s) string")
        value = url.strip()
        parsed = urlparse(value)
        scheme = (parsed.scheme or "").lower()
        if scheme == "file":
            if not self.allow_file_urls:
                raise self._deny("local file URLs are not allowed in the managed browser", value)
            return value
        if scheme not in ("http", "https") or not parsed.hostname:
            raise self._deny("managed browser only opens http(s) URLs", value)
        if parsed.username or parsed.password:
            raise self._deny("URLs with embedded credentials are not allowed", value)
        host = parsed.hostname.lower().rstrip(".")
        if not self._host_allowed(host):
            if host in ("localhost", "127.0.0.1", "::1"):
                raise self._deny("managed browser is limited to loopback test pages unless real domains are explicitly authorized", value)
            raise self._deny("domain is not authorized for the managed browser: " + host, value)
        try:
            port = parsed.port
        except ValueError:
            raise self._deny("invalid URL port", value)
        if port is not None and not (1 <= port <= 65535):
            raise self._deny("invalid URL port", value)
        return value

    def check_navigation(self, current_url: str, next_url: str) -> str:
        """A navigation (link/redirect/popup) must stay in the authorized scope."""
        return self.check_url(next_url)

    def check_download(self, url: str = "") -> None:
        if not self.allow_downloads:
            raise self._deny("downloads are not allowed by the browser policy", url)
        if not url:
            raise self._deny("download URL is missing; URL policy check required", "")
        try:
            self.check_url(url)
        except InvalidArguments as exc:
            raise self._deny("download URL is not authorized by the browser policy", url) from exc


MAX_POLICY_FILE_BYTES = 16 * 1024


def browser_policy_from_config(
    data_dir: str | os.PathLike | None = None,
    env: dict[str, str] | None = None,
) -> BrowserUrlPolicy:
    """Load the explicit user browser policy; default stays loopback-only.

    Order: ``AIVELA_BROWSER_POLICY_FILE`` (path to a JSON object), then the
    ``AIVELA_BROWSER_AUTHORIZED_DOMAINS`` environment variable (comma-separated
    exact hostnames; present-but-empty means loopback only and overrides a
    data-dir file), then ``<data_dir>/browser-policy.json``, then the default
    loopback policy. The JSON file uses the ``BrowserUrlPolicy.from_config``
    keys; unknown keys, wildcards and malformed values raise
    ``InvalidArguments`` so an explicit but broken policy is never silently
    treated as authorization. Page content can never change this policy; only
    local user config can.
    """
    source_env = os.environ if env is None else env
    path: Path | None = None
    raw_file = str(source_env.get("AIVELA_BROWSER_POLICY_FILE") or "").strip()
    if raw_file:
        path = Path(raw_file).expanduser()
    elif "AIVELA_BROWSER_AUTHORIZED_DOMAINS" in source_env:
        raw_domains = str(source_env.get("AIVELA_BROWSER_AUTHORIZED_DOMAINS") or "")
        domains = [part.strip() for part in raw_domains.split(",") if part.strip()]
        return BrowserUrlPolicy(authorized_domains=domains)
    elif data_dir is not None:
        candidate = Path(data_dir) / "browser-policy.json"
        if candidate.is_file():
            path = candidate
    if path is None:
        return BrowserUrlPolicy()
    if not path.is_file():
        raise InvalidArguments(f"browser policy file not found: {path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InvalidArguments(f"browser policy file could not be read: {exc}") from exc
    if len(raw) > MAX_POLICY_FILE_BYTES:
        raise InvalidArguments("browser policy file is too large")
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise InvalidArguments(f"browser policy file is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise InvalidArguments("browser policy file must contain a JSON object")
    return BrowserUrlPolicy.from_config(value)


def validate_loopback_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip() or len(url) > 500:
        raise InvalidArguments("url must be a short http(s) string")
    value = url.strip()
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise InvalidArguments("managed browser only opens http(s) URLs")
    host = parsed.hostname.lower()
    if host not in ALLOWED_HOSTS:
        raise Refused("managed browser is limited to loopback test pages (localhost/127.0.0.1/::1)")
    return value


@dataclass
class _TabState:
    """Per-tab identity, observation revision and URL/document tracking.

    Every managed page/tab in the shared temporary profile has its own stable
    ``tab_id``, its own virtual ``WindowKey`` (native_window_id ``managed-page-N``),
    its own document/tab revisions and its own snapshot/fingerprint.  Element
    tokens are bound to this state, so a token issued for one tab/document is
    never valid for another tab."""

    page: Any
    key: WindowKey
    tab_id: str
    tab_revision: int = 0
    document_id: str | None = None
    document_revision: int = 0
    last_url: str = ""
    last_doc_url: str = ""
    snapshot_id: str | None = None
    fingerprint: str | None = None
    revision: int = 0
    doc_check_pending: bool = False
    closed: bool = False


class BrowserAdapter:
    """One managed, isolated browser profile exposing each tab as a virtual window."""

    def __init__(
        self,
        *,
        executable_path: str | None = None,
        headless: bool = True,
        profile_root: str | os.PathLike | None = None,
        generation: str | None = None,
        viewport: tuple[int, int] = (1280, 800),
        url_policy: BrowserUrlPolicy | None = None,
        enforce_policy_on_subresources: bool = False,
    ):
        self.executable_path = executable_path or browser_executable()
        self.url_policy = url_policy or BrowserUrlPolicy()
        self.headless = bool(headless)
        # Opt-in: abort every browser request (including scripts/styles/images)
        # whose URL is outside the trusted BrowserUrlPolicy. Real authorized
        # pages often embed third-party fonts/analytics on unreachable hosts
        # that would otherwise hang parser/subresource loading indefinitely.
        self.enforce_policy_on_subresources = bool(enforce_policy_on_subresources)
        self.profile_root = Path(profile_root) if profile_root else None
        self.generation = generation or f"browser-playwright-{uuid.uuid4().hex[:10]}"
        self.viewport = (int(viewport[0]), int(viewport[1]))
        self.capabilities = DriverCapabilities(
            structured=True,
            background=True,
            verification="readback",
            screenshots=False,
            browser=True,
            launch=False,
            backend="browser",
        )
        self._playwright: Any = None
        self._context: Any = None
        self._profile_dir: Path | None = None
        self._closed = False
        self._dropping = False
        # Multi-tab state: all tabs live in the same isolated persistent
        # context/profile and are governed by the same BrowserUrlPolicy.  The
        # active tab's fields are also exposed through the legacy attributes
        # below so single-tab callers/tests keep working unchanged.
        self._tabs: dict[str, _TabState] = {}
        self._tab_order: list[str] = []
        self._active_tab_id: str | None = None
        self._next_tab_index = 1
        self._tokens: dict[str, dict] = {}
        self._seen_pages: set[int] = set()
        self._background_tasks: set[Any] = set()
        self.popup_events: list[dict] = []
        self.tab_events: list[dict] = []
        self.download_events: list[dict] = []
        self.upload_events: list[dict] = []

    # ------------------------------------------------- legacy active-tab view
    # These attributes were public-ish in V2/V3 single-tab tests and scripts;
    # they now read/write the active tab state so single-tab code is unchanged.
    def _active_tab(self) -> _TabState | None:
        if self._active_tab_id is None:
            return None
        return self._tabs.get(self._active_tab_id)

    def _legacy_tab(self) -> _TabState | None:
        return self._active_tab()

    @property
    def _page(self) -> Any:
        tab = self._legacy_tab()
        return tab.page if tab is not None else None

    @_page.setter
    def _page(self, value: Any) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.page = value
            return
        if value is None:
            return
        tab = self._register_tab(value, make_active=True)

    @property
    def _key(self) -> WindowKey | None:
        tab = self._legacy_tab()
        return tab.key if tab is not None else None

    @_key.setter
    def _key(self, value: WindowKey | None) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.key = value

    @property
    def _tab_id(self) -> str | None:
        tab = self._legacy_tab()
        return tab.tab_id if tab is not None else None

    @_tab_id.setter
    def _tab_id(self, value: str | None) -> None:
        tab = self._legacy_tab()
        if tab is None or value is None:
            return
        new = str(value)
        old = tab.tab_id
        if not new or new == old:
            return
        self._tabs.pop(old, None)
        tab.tab_id = new
        self._tabs[new] = tab
        self._tab_order = [new if item == old else item for item in self._tab_order]
        if self._active_tab_id == old:
            self._active_tab_id = new

    @property
    def _tab_revision(self) -> int:
        tab = self._legacy_tab()
        return tab.tab_revision if tab is not None else 0

    @_tab_revision.setter
    def _tab_revision(self, value: int) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.tab_revision = int(value)

    @property
    def _document_id(self) -> str | None:
        tab = self._legacy_tab()
        return tab.document_id if tab is not None else None

    @_document_id.setter
    def _document_id(self, value: str | None) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.document_id = value

    @property
    def _document_revision(self) -> int:
        tab = self._legacy_tab()
        return tab.document_revision if tab is not None else 0

    @_document_revision.setter
    def _document_revision(self, value: int) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.document_revision = int(value)

    @property
    def _last_url(self) -> str:
        tab = self._legacy_tab()
        return tab.last_url if tab is not None else ""

    @_last_url.setter
    def _last_url(self, value: str) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.last_url = str(value or "")

    @property
    def _last_doc_url(self) -> str:
        tab = self._legacy_tab()
        return tab.last_doc_url if tab is not None else ""

    @_last_doc_url.setter
    def _last_doc_url(self, value: str) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.last_doc_url = str(value or "")

    @property
    def _revision(self) -> int:
        tab = self._legacy_tab()
        return tab.revision if tab is not None else 0

    @_revision.setter
    def _revision(self, value: int) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.revision = int(value)

    @property
    def _snapshot_id(self) -> str | None:
        tab = self._legacy_tab()
        return tab.snapshot_id if tab is not None else None

    @_snapshot_id.setter
    def _snapshot_id(self, value: str | None) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.snapshot_id = value

    @property
    def _fingerprint(self) -> str | None:
        tab = self._legacy_tab()
        return tab.fingerprint if tab is not None else None

    @_fingerprint.setter
    def _fingerprint(self, value: str | None) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.fingerprint = value

    @property
    def _doc_check_pending(self) -> bool:
        tab = self._legacy_tab()
        return tab.doc_check_pending if tab is not None else False

    @_doc_check_pending.setter
    def _doc_check_pending(self, value: bool) -> None:
        tab = self._legacy_tab()
        if tab is not None:
            tab.doc_check_pending = bool(value)

    # ---------------------------------------------------------------- capability
    def available(self) -> bool:
        return bool(self.executable_path) and importlib.util.find_spec("playwright") is not None

    def unavailable_reason(self) -> str:
        missing = []
        if importlib.util.find_spec("playwright") is None:
            missing.append("Playwright (install playwright==1.56.0)")
        if not self.executable_path:
            missing.append("Microsoft Edge or Chrome")
        return "managed browser unavailable: missing " + " and ".join(missing)

    async def start(self) -> None:
        # Lazy: the browser process starts on the first explicit open().
        self._closed = False

    async def _drop_session(self) -> None:
        """Close the managed browser context and its temporary profile.

        Leaves the adapter reusable (``open()`` launches a fresh context); a
        policy violation drops the whole session (all tabs) so an unauthorized
        page can never be observed or acted on afterwards."""
        self._dropping = True
        try:
            for closer in (self._context, self._playwright):
                if closer is None:
                    continue
                try:
                    if closer is self._context:
                        await closer.close()
                    else:
                        await closer.stop()
                except Exception:  # noqa: BLE001 - closing is best effort
                    pass
        finally:
            self._dropping = False
        self._context = None
        self._playwright = None
        self._tabs = {}
        self._tab_order = []
        self._active_tab_id = None
        self._next_tab_index = 1
        self._tokens = {}
        self._seen_pages = set()
        if self._profile_dir is not None:
            shutil.rmtree(self._profile_dir, ignore_errors=True)
            self._profile_dir = None

    async def close(self) -> None:
        self._closed = True
        await self._drop_session()

    def validate_url(self, url: str) -> str:
        return self.url_policy.check_url(url)

    # --------------------------------------------------------------- tab helpers
    def _iter_tabs(self) -> list[_TabState]:
        tabs = []
        for tab_id in self._tab_order:
            tab = self._tabs.get(tab_id)
            if tab is not None:
                tabs.append(tab)
        return tabs

    @staticmethod
    def _page_closed(page: Any) -> bool:
        if page is None:
            return True
        try:
            return bool(page.is_closed())
        except Exception:  # noqa: BLE001
            return False

    def _register_tab(self, page: Any, *, make_active: bool, index: int | None = None) -> _TabState:
        if index is None:
            index = self._next_tab_index
            self._next_tab_index += 1
        else:
            self._next_tab_index = max(self._next_tab_index, int(index) + 1)
        tab_id = f"tab-{uuid.uuid4().hex[:10]}"
        while tab_id in self._tabs:
            tab_id = f"tab-{uuid.uuid4().hex[:10]}"
        key = WindowKey(
            platform="browser",
            desktop_session="1",
            pid=0,
            process_start="managed-browser",
            native_window_id=f"managed-page-{index}",
            lifecycle=1,
        )
        tab = _TabState(page=page, key=key, tab_id=tab_id)
        self._tabs[tab_id] = tab
        self._tab_order.append(tab_id)
        if make_active or self._active_tab_id is None:
            self._active_tab_id = tab_id
        self._seen_pages.add(id(page))
        try:
            page.on("popup", self._on_new_page_event)
            page.on("download", self._on_download)
            page.on("filechooser", lambda chooser, tid=tab_id: self._on_file_chooser(chooser, tid))
            page.on("framenavigated", lambda frame, tid=tab_id: self._on_frame_navigated(frame, tid))
            page.on("close", lambda _p=None, tid=tab_id: self._on_page_closed(tid))
        except Exception:  # noqa: BLE001 - listeners are best effort; URL checks still run
            pass
        return tab

    def _resolve_tab(self, window: Any) -> _TabState | None:
        if window is None:
            return None
        try:
            wanted = window.key()
        except Exception:  # noqa: BLE001
            return None
        for tab in self._iter_tabs():
            try:
                if tab.key is not None and tab.key.key() == wanted:
                    return tab
            except Exception:  # noqa: BLE001
                continue
        return None

    def _tab_from_ref(self, ref: Any) -> _TabState | None:
        if isinstance(ref, str):
            return self._tabs.get(ref)
        tab = self._resolve_tab(ref)
        if tab is not None:
            return tab
        tab_id = getattr(ref, "tab_id", None)
        if isinstance(tab_id, str):
            return self._tabs.get(tab_id)
        return None

    def _clear_tab_tokens(self, tab_id: str | None) -> None:
        if not tab_id:
            return
        self._tokens = {
            token: binding for token, binding in self._tokens.items()
            if binding.get("tab_id") != tab_id
        }

    def _bump_all_tabs(self, *, exclude: str | None = None) -> None:
        """A tab was added/refused/closed: every existing tab's revision
        advances and its element tokens become stale."""
        for tab in self._iter_tabs():
            if exclude is not None and tab.tab_id == exclude:
                continue
            tab.tab_revision += 1
            self._clear_tab_tokens(tab.tab_id)

    def _finalize_tab_closed(self, tab: _TabState) -> None:
        if tab.closed:
            return
        tab.closed = True
        tab.tab_revision += 1
        self._clear_tab_tokens(tab.tab_id)
        self._tabs.pop(tab.tab_id, None)
        self._tab_order = [item for item in self._tab_order if item != tab.tab_id]
        try:
            url = str(getattr(tab.page, "url", "") or "")
        except Exception:  # noqa: BLE001
            url = ""
        self.tab_events.append({"event": "closed", "tab_id": tab.tab_id, "url": url[:200]})
        if self._active_tab_id == tab.tab_id:
            self._active_tab_id = None
            for other in self._iter_tabs():
                if not other.closed and other.page is not None and not self._page_closed(other.page):
                    self._active_tab_id = other.tab_id
                    break

    async def open(self, url: str) -> dict:
        target = self.validate_url(url)
        if self._closed:
            raise Refused("the managed browser adapter is closed")
        if not self.available():
            raise DriverUnavailable(self.unavailable_reason())
        try:
            if self._context is None:
                from playwright.async_api import async_playwright

                root = self.profile_root
                if root is not None:
                    root.mkdir(parents=True, exist_ok=True)
                self._profile_dir = Path(tempfile.mkdtemp(prefix="aivela-browser-", dir=str(root) if root else None))
                downloads_dir = self._profile_dir / "downloads"
                try:
                    downloads_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    downloads_dir = self._profile_dir
                self._playwright = await async_playwright().start()
                self._context = await self._playwright.chromium.launch_persistent_context(
                    str(self._profile_dir),
                    executable_path=str(self.executable_path),
                    headless=self.headless,
                    viewport={"width": self.viewport[0], "height": self.viewport[1]},
                    downloads_path=str(downloads_dir),
                    args=["--no-first-run", "--disable-features=Translate"],
                )
                pages = getattr(self._context, "pages", None) or []
                page = pages[0] if pages else await self._context.new_page()
                try:
                    self._context.on("page", self._on_new_page_event)
                except Exception:  # noqa: BLE001
                    pass
                if self.enforce_policy_on_subresources:
                    try:
                        await self._context.route("**/*", self._route_request)
                    except Exception:  # noqa: BLE001 - routing is best effort
                        pass
                tab = self._register_tab(page, make_active=True, index=1)
            else:
                tab = self._active_tab()
                if tab is None or tab.closed or tab.page is None or self._page_closed(tab.page):
                    open_tabs = [
                        item for item in self._iter_tabs()
                        if item.page is not None and not item.closed and not self._page_closed(item.page)
                    ]
                    if open_tabs:
                        tab = open_tabs[0]
                        self._active_tab_id = tab.tab_id
                    else:
                        page = await self._context.new_page()
                        tab = self._register_tab(page, make_active=True)
                else:
                    self._active_tab_id = tab.tab_id
            # Wait for the document itself, not every third-party subresource:
            # real authorized pages often have slow ads/analytics that would
            # otherwise make the whole open() time out.
            await tab.page.goto(target, wait_until="domcontentloaded", timeout=15000)
            try:
                await tab.page.wait_for_timeout(100)
            except Exception:
                pass
            final_url = tab.page.url
            try:
                self.url_policy.check_navigation(target, final_url)
            except Refused:
                self.url_policy.denied_events.append(
                    {"reason": "redirect left the authorized browser scope", "url": str(final_url)[:200]}
                )
                await self._drop_session()
                raise
            tab.last_url = final_url
            try:
                state = await self._read_frame_state(tab.page)
                self._apply_document_state(
                    tab, str(state.get("doc_id") or ""), str(state.get("url") or final_url)
                )
            except Exception:  # noqa: BLE001 - identity is confirmed at observe()
                pass
            return {
                "ok": True,
                "url": final_url,
                "title": await tab.page.title(),
                "tab_id": tab.tab_id,
                "native_window_id": tab.key.native_window_id,
            }
        except (InvalidArguments, Refused, DriverUnavailable):
            raise
        except Exception as exc:  # noqa: BLE001 - browser launch/navigation failure
            if self._context is not None:
                await self._drop_session()
            raise DriverUnavailable(f"managed browser could not open the page: {type(exc).__name__}: {exc}"[:240]) from exc

    async def open_new_tab(self, url: str) -> dict:
        """Open another managed tab in the same isolated temp profile.

        The new tab is subject to the same BrowserUrlPolicy (an unauthorized
        URL is refused before any page is created); existing tabs advance
        their tab_revision so old tokens become stale. The active tab stays
        unchanged unless there was none; use ``focus_tab`` to switch."""
        target = self.validate_url(url)
        if self._closed:
            raise Refused("the managed browser adapter is closed")
        if not self.available():
            raise DriverUnavailable(self.unavailable_reason())
        if self._context is None:
            opened = await self.open(target)
            tab = self._active_tab()
            if tab is not None:
                opened["tab_revision"] = tab.tab_revision
            return opened
        page = None
        tab = None
        try:
            page = await self._context.new_page()
            tab = self._register_tab(page, make_active=False)
            self._bump_all_tabs(exclude=tab.tab_id)
            await page.goto(target, wait_until="load", timeout=15000)
            try:
                await page.wait_for_timeout(100)
            except Exception:
                pass
            final_url = page.url
            try:
                self.url_policy.check_navigation(target, final_url)
            except Refused:
                self.url_policy.denied_events.append(
                    {"reason": "new tab redirect left the authorized browser scope", "url": str(final_url)[:200]}
                )
                try:
                    await page.close()
                except Exception:  # noqa: BLE001
                    pass
                self._finalize_tab_closed(tab)
                raise
            tab.last_url = final_url
            try:
                state = await self._read_frame_state(page)
                self._apply_document_state(tab, str(state.get("doc_id") or ""), str(state.get("url") or final_url))
            except Exception:  # noqa: BLE001
                pass
            self.tab_events.append({"event": "opened", "tab_id": tab.tab_id, "url": final_url[:200]})
            return {
                "ok": True,
                "url": final_url,
                "title": await page.title(),
                "tab_id": tab.tab_id,
                "tab_revision": tab.tab_revision,
                "native_window_id": tab.key.native_window_id,
            }
        except (InvalidArguments, Refused, DriverUnavailable):
            raise
        except Exception as exc:  # noqa: BLE001
            if page is not None:
                try:
                    await page.close()
                except Exception:  # noqa: BLE001
                    pass
            if tab is not None:
                self._finalize_tab_closed(tab)
            raise DriverUnavailable(f"managed browser could not open a new tab: {type(exc).__name__}: {exc}"[:240]) from exc

    async def focus_tab(self, ref: WindowKey | str) -> dict:
        """Make an open tab the active tab (safe: no observation is triggered)."""
        tab = self._tab_from_ref(ref)
        if tab is None or tab.closed or tab.page is None or self._page_closed(tab.page):
            return {"ok": False, "status": "refused", "reason": "the browser tab is not open"}
        self._active_tab_id = tab.tab_id
        try:
            url = str(tab.page.url or "")
        except Exception:  # noqa: BLE001
            url = ""
        self.tab_events.append({"event": "focused", "tab_id": tab.tab_id, "url": url[:200]})
        return {"ok": True, "status": "focused", "tab_id": tab.tab_id, "url": url[:200]}

    async def close_tab(self, ref: WindowKey | str) -> dict:
        """Close one managed tab without disturbing the other tabs."""
        tab = self._tab_from_ref(ref)
        if tab is None or tab.closed:
            return {"ok": False, "status": "refused", "reason": "the browser tab is not open"}
        tab_id = tab.tab_id
        try:
            if tab.page is not None and not self._page_closed(tab.page):
                await tab.page.close()
        except Exception:  # noqa: BLE001
            pass
        self._finalize_tab_closed(tab)
        remaining = [item for item in self._iter_tabs() if not item.closed]
        return {
            "ok": True,
            "status": "closed",
            "tab_id": tab_id,
            "remaining_tabs": len(remaining),
            "active_tab_id": self._active_tab_id,
        }

    # ------------------------------------------------------- document/tab state
    def _schedule(self, coro: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                coro.close()
            except Exception:  # noqa: BLE001
                pass
            return
        try:
            task = loop.create_task(coro)
        except Exception:  # noqa: BLE001
            try:
                coro.close()
            except Exception:  # noqa: BLE001
                pass
            return
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _read_frame_state(self, page: Any = None) -> dict:
        target = page if page is not None else self._page
        if target is None:
            raise DriverUnavailable("the managed browser page is not open")
        data = await target.evaluate(_STATE_JS)
        if not isinstance(data, dict):
            raise StaleState("browser document state is unavailable; observe again")
        return data

    def _apply_document_state(self, tab: _TabState | None, main_doc_id: str, main_url: str) -> bool:
        """Track one tab's main document identity/URL; a change bumps that
        tab's document revision and invalidates its element tokens."""
        if tab is None:
            return False
        doc_id = str(main_doc_id or "")
        url = str(main_url or "")
        if doc_id == (tab.document_id or "") and url == (tab.last_doc_url or ""):
            if doc_id or url:
                tab.doc_check_pending = False
                return False
        if not doc_id and not url and not tab.document_id and not tab.last_doc_url:
            return False
        tab.document_id = doc_id or None
        tab.last_doc_url = url
        tab.document_revision += 1
        self._clear_tab_tokens(tab.tab_id)
        tab.doc_check_pending = False
        return True

    def _on_frame_navigated(self, frame: Any, tab_id: str | None = None) -> None:
        # Any frame navigation/reload invalidates that tab's element tokens;
        # the concrete document revision advances when verified.
        tab = self._tabs.get(tab_id) if tab_id else self._active_tab()
        if tab is None:
            return
        self._clear_tab_tokens(tab.tab_id)
        try:
            if frame is getattr(tab.page, "main_frame", None):
                tab.doc_check_pending = True
        except Exception:  # noqa: BLE001
            pass

    def _on_page_closed(self, tab_id: str | None = None, page: Any = None) -> None:
        if self._dropping:
            return
        tab = self._tabs.get(tab_id) if tab_id else None
        if tab is None and page is not None:
            for candidate in self._iter_tabs():
                if candidate.page is page:
                    tab = candidate
                    break
        if tab is not None:
            self._finalize_tab_closed(tab)

    def _on_new_page_event(self, page: Any) -> None:
        self._schedule(self._handle_new_page(page))

    async def _handle_new_page(self, page: Any) -> None:
        """Classify a popup/new tab, then adopt or close it.

        All tabs share the same temporary profile and the same trusted
        BrowserUrlPolicy. Authorized same-scope tabs are adopted as stable
        per-tab windows (new tab_id/WindowKey) instead of being closed;
        unauthorized or unknown-URL popups are refused and closed. Either way
        existing tabs advance their tab_revision and tokens become stale."""
        if page is None:
            return
        if any(tab.page is page for tab in self._iter_tabs()):
            return
        key = id(page)
        if key in self._seen_pages:
            return
        self._seen_pages.add(key)
        url = ""
        try:
            url = str(page.url or "")
        except Exception:  # noqa: BLE001
            url = ""
        if not url or url == "about:blank":
            deadline = time.monotonic() + 1.2
            while time.monotonic() < deadline:
                try:
                    await page.wait_for_timeout(50)
                except Exception:  # noqa: BLE001
                    break
                try:
                    current = str(page.url or "")
                except Exception:  # noqa: BLE001
                    current = ""
                if current and current != "about:blank":
                    url = current
                    break
        # The page may have been registered explicitly by open_new_tab while
        # we waited for its URL; never adopt/bump it twice.
        if any(tab.page is page for tab in self._iter_tabs()):
            return
        self._bump_all_tabs()
        allowed = bool(url) and self._is_allowed(url)
        if allowed:
            tab = self._register_tab(page, make_active=False)
            tab.last_url = url
            try:
                state = await self._read_frame_state(page)
                self._apply_document_state(tab, str(state.get("doc_id") or ""), str(state.get("url") or url))
            except Exception:  # noqa: BLE001 - identity is confirmed at observe()
                pass
            self.popup_events.append(
                {"outcome": "adopted", "scope": "authorized", "url": url[:200], "tab_id": tab.tab_id}
            )
            self.tab_events.append({"event": "adopted", "tab_id": tab.tab_id, "url": url[:200]})
        else:
            reason = "unauthorized popup closed" if url else "popup with unknown URL closed"
            self.url_policy.denied_events.append({"reason": reason, "url": url[:200]})
            self.popup_events.append({"outcome": "closed", "scope": "unauthorized", "url": url[:200]})
            self.tab_events.append({"event": "refused", "url": url[:200]})
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass

    def _on_download(self, download: Any) -> None:
        self._schedule(self._handle_download(download))

    async def _route_request(self, route: Any) -> None:
        """Opt-in request guard: only policy-authorized URLs may load."""
        try:
            url = str(route.request.url or "")
        except Exception:  # noqa: BLE001
            url = ""
        if url.startswith(("about:", "data:", "blob:")):
            try:
                await route.continue_()
            except Exception:  # noqa: BLE001
                pass
            return
        if url and self._is_allowed(url):
            try:
                await route.continue_()
                return
            except Exception:  # noqa: BLE001
                return
        try:
            await route.abort()
        except Exception:  # noqa: BLE001
            pass

    async def _handle_download(self, download: Any) -> None:
        url = ""
        try:
            url = str(getattr(download, "url", "") or "")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.url_policy.check_download(url)
        except (InvalidArguments, Refused):
            self.download_events.append({"outcome": "refused", "url": url[:200]})
            try:
                await download.cancel()
            except Exception:  # noqa: BLE001
                pass
            return
        saved_in_temp = False
        try:
            path = await asyncio.wait_for(download.path(), timeout=3.0)
            if path and self._profile_dir is not None:
                try:
                    Path(path).resolve().relative_to(self._profile_dir.resolve())
                    saved_in_temp = True
                except Exception:  # noqa: BLE001
                    saved_in_temp = False
        except Exception:  # noqa: BLE001 - metadata best effort
            saved_in_temp = False
        self.download_events.append(
            {"outcome": "allowed", "url": url[:200], "saved_in_temp_profile": saved_in_temp}
        )

    def _on_file_chooser(self, chooser: Any, tab_id: str | None = None) -> None:
        self._schedule(self._handle_file_chooser(chooser, tab_id))

    async def _handle_file_chooser(self, chooser: Any, tab_id: str | None = None) -> None:
        """Refuse every upload chooser without reading any user file."""
        url = ""
        try:
            tab = self._tabs.get(tab_id) if tab_id else self._active_tab()
            page = tab.page if tab is not None else self._page
            url = str(page.url or "") if page is not None else ""
        except Exception:  # noqa: BLE001
            pass
        self.upload_events.append({"outcome": "refused", "reason": "file chooser refused by policy"})
        self.url_policy.denied_events.append(
            {"reason": "file chooser refused by policy", "url": url[:200]}
        )
        try:
            # Playwright intercepts the OS dialog; submitting an empty file
            # list dismisses it without touching the filesystem.
            await chooser.set_files([], timeout=1000)
        except Exception:  # noqa: BLE001
            pass

    async def _drain_background(self, timeout: float = 2.0) -> None:
        tasks = [t for t in list(self._background_tasks) if not t.done()]
        if not tasks:
            return
        try:
            await asyncio.wait(tasks, timeout=timeout)
        except Exception:  # noqa: BLE001
            pass

    def _is_allowed(self, url: str) -> bool:
        try:
            self.url_policy.check_url(str(url))
            return True
        except Exception:  # noqa: BLE001
            return False

    # ---------------------------------------------------------------- driver port
    async def list_windows(self, scope: Any = None) -> list[WindowInfo]:
        windows: list[WindowInfo] = []
        for tab in self._iter_tabs():
            page = tab.page
            if tab.closed or page is None or self._page_closed(page):
                continue
            try:
                title = await page.title()
                url = page.url
            except Exception:  # noqa: BLE001
                continue
            frame_count: int | None = None
            blocked_count = 0
            try:
                state = await self._read_frame_state(page)
                state_url = str(state.get("url") or url)
                if state_url:
                    self._apply_document_state(tab, str(state.get("doc_id") or ""), state_url)
                frames = state.get("frames")
                frame_count = len(frames) if isinstance(frames, list) else 0
                blocked = state.get("blocked_frames")
                blocked_count = len(blocked) if isinstance(blocked, list) else 0
            except Exception:  # noqa: BLE001 - best effort metadata
                pass
            windows.append(
                WindowInfo(
                    key=tab.key,
                    title=f"{title} - Managed Browser" if title else "Managed Browser",
                    app_name="Managed Browser",
                    bounds=(0, 0, self.viewport[0], self.viewport[1]),
                    is_on_screen=True,
                    minimized=False,
                    z_index=50,
                    extra={
                        "url": url,
                        "tab_id": tab.tab_id,
                        "tab_revision": tab.tab_revision,
                        "document_id": tab.document_id,
                        "document_revision": tab.document_revision,
                        "frame_count": frame_count,
                        "blocked_frame_count": blocked_count,
                        "active": tab.tab_id == self._active_tab_id,
                    },
                )
            )
        return windows

    def _handle(self, window: WindowKey, snapshot_id: str | None, tree_revision: int | None) -> SnapshotHandle:
        return SnapshotHandle(
            backend="browser",
            driver_generation=self.generation,
            window=window,
            snapshot_id=snapshot_id,
            tree_revision=tree_revision,
        )

    async def observe_window(
        self,
        window: WindowKey,
        *,
        query: str | None = None,
        max_elements: int | None = None,
        since: str | None = None,
        session: str | None = None,
    ) -> WindowObservation:
        now_ns = monotonic_ns()
        tab = self._resolve_tab(window)
        if tab is None or tab.page is None or tab.closed or self._page_closed(tab.page):
            return WindowObservation(
                handle=self._handle(window, None, None),
                sampled_monotonic_ns=now_ns,
                completeness=UNAVAILABLE,
                elements=[],
                source="browser",
                reason="the managed browser page is not open",
            )
        try:
            if self._page_closed(tab.page):
                raise RuntimeError("the managed browser page was closed")
            if tab.page.url and not self._is_allowed(tab.page.url):
                self.url_policy.denied_events.append({"reason": "observation refused: page outside authorized scope", "url": str(tab.page.url)[:200]})
                await self._drop_session()
                return WindowObservation(
                    handle=self._handle(window, None, None), sampled_monotonic_ns=now_ns,
                    completeness=UNAVAILABLE, elements=[], source="browser",
                    reason="the current page is outside the authorized browser scope",
                )
            tab.last_url = str(tab.page.url or tab.last_url)
            data = await tab.page.evaluate(_COLLECT_JS, SELECTOR)
        except Exception as exc:  # noqa: BLE001 - a failed read is unavailable, not empty
            return WindowObservation(
                handle=self._handle(window, None, None),
                sampled_monotonic_ns=now_ns,
                completeness=UNAVAILABLE,
                elements=[],
                source="browser",
                reason=f"browser observation failed: {type(exc).__name__}: {exc}"[:200],
            )
        raw = data.get("elements") if isinstance(data, dict) else []
        raw = [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []
        if query:
            q = str(query).casefold()
            raw = [e for e in raw if q in str(e.get("name") or "").casefold() or q in str(e.get("role") or "").casefold() or q in str(e.get("automation_id") or "").casefold()]
        limit = min(int(max_elements) if isinstance(max_elements, int) and not isinstance(max_elements, bool) else 120, MAX_BROWSER_ELEMENTS)
        raw = raw[: max(1, limit)]
        url = str(data.get("url") or "") if isinstance(data, dict) else ""
        title = str(data.get("title") or "") if isinstance(data, dict) else ""
        main_doc_id = str(data.get("doc_id") or "") if isinstance(data, dict) else ""
        self._apply_document_state(tab, main_doc_id, url)
        frames_meta: list[dict] = []
        raw_frames = data.get("frames") if isinstance(data, dict) else []
        if isinstance(raw_frames, list):
            for fr in raw_frames:
                if not isinstance(fr, dict):
                    continue
                fp = fr.get("frame_path")
                fp = [int(v) for v in fp if isinstance(v, int)] if isinstance(fp, list) else []
                frames_meta.append({
                    "frame_path": fp,
                    "url": str(fr.get("url") or "")[:200],
                    "doc_id": str(fr.get("doc_id") or ""),
                })
        blocked_frames: list[dict] = []
        raw_blocked = data.get("blocked_frames") if isinstance(data, dict) else []
        if isinstance(raw_blocked, list):
            for fr in raw_blocked:
                if not isinstance(fr, dict):
                    continue
                fp = fr.get("frame_path")
                fp = [int(v) for v in fp if isinstance(v, int)] if isinstance(fp, list) else []
                blocked_frames.append({
                    "frame_path": fp,
                    "src": str(fr.get("src") or "")[:200],
                    "reason": str(fr.get("reason") or "frame refused")[:80],
                })
        normalized: list[dict] = []
        for row, item in enumerate(raw):
            idx = int(item.get("index", row))
            role = str(item.get("role") or "Button")
            name = str(item.get("name") or "")
            aid = str(item.get("automation_id") or "")
            secure = bool(item.get("secure")) or looks_password_field(
                {"name": name, "role": role, "is_password": bool(item.get("secure")), "secure": bool(item.get("secure"))}
            )
            value = item.get("value")
            if secure:
                value = None
            frame_path = item.get("frame_path")
            frame_path = [int(v) for v in frame_path if isinstance(v, int)] if isinstance(frame_path, list) else []
            normalized.append({
                "row": row,
                "index": idx,
                "role": role,
                "name": name,
                "aid": aid,
                "secure": secure,
                "value": value if isinstance(value, str) else None,
                "checked": item.get("checked"),
                "enabled": bool(item.get("enabled", True)),
                "actions": list(item.get("actions") or []),
                "frame": tuple(int(v) for v in (item.get("frame") or [0, 0, 0, 0])),
                "frame_path": frame_path,
                "frame_url": str(item.get("frame_url") or "")[:200],
                "doc_id": str(item.get("doc_id") or ""),
                "input_type": str(item.get("inputType") or ""),
                "upload": bool(item.get("upload")),
            })
        fingerprint = repr(
            (
                tab.tab_id,
                tab.tab_revision,
                tab.document_id,
                tab.document_revision,
                url,
                title,
                frames_meta,
                blocked_frames,
                [
                    (
                        e["index"], e["role"], e["aid"], e["name"], e["value"], e["checked"],
                        e["enabled"], e["frame"], e["frame_path"], e["doc_id"], e["input_type"], e["upload"],
                    )
                    for e in normalized
                ],
            )
        )
        if tab.fingerprint != fingerprint or tab.snapshot_id is None:
            tab.revision += 1
            tab.fingerprint = fingerprint
            tab.snapshot_id = f"browser-{tab.revision}-{uuid.uuid4().hex[:8]}"
        else:
            # Same DOM: return the same snapshot/tree revision so the
            # environment can take its unchanged fast path.
            pass
        # Rotate only this tab's tokens; tokens belonging to other tabs stay
        # bound to their own tab/document and are never valid here.
        self._clear_tab_tokens(tab.tab_id)
        elements: list[dict] = []
        for item in normalized:
            row = item["row"]
            idx = item["index"]
            role = item["role"]
            name = item["name"]
            aid = item["aid"]
            frame_path = item["frame_path"]
            frame_tag = "-".join(str(p) for p in frame_path) or "main"
            token = (
                f"b{tab.revision}:t{tab.tab_revision}:d{tab.document_revision}"
                f":{tab.tab_id}:f{frame_tag}:{idx}:{(aid or role)[:24]}"
            )
            self._tokens[token] = {
                "page": tab.page,
                "tab_id": tab.tab_id,
                "tab_revision": tab.tab_revision,
                "document_id": tab.document_id,
                "document_revision": tab.document_revision,
                "frame_path": list(frame_path),
                "frame_doc_id": item["doc_id"],
                "index": idx,
                "role": role,
                "name": name,
                "automation_id": aid,
                "input_type": item["input_type"],
                "upload": item["upload"],
                "url": url,
            }
            elements.append(
                {
                    "row": row,
                    "element_token": token,
                    "role": role,
                    "name": name,
                    "automation_id": aid or None,
                    "enabled": item["enabled"],
                    "selected": bool(item["checked"]) if item["checked"] is not None else None,
                    "actions": list(item["actions"]),
                    "frame": item["frame"],
                    "depth": 2,
                    "parent_row": None,
                    "value": item["value"],
                    "secure": item["secure"],
                    "checked": item["checked"],
                    "frame_path": list(frame_path),
                    "frame_url": item["frame_url"],
                    "document_id": item["doc_id"],
                    "input_type": item["input_type"],
                    "upload": item["upload"],
                }
            )
        blocked_note = (
            f"{len(blocked_frames)} cross-origin/inaccessible frame(s) refused" if blocked_frames else None
        )
        return WindowObservation(
            handle=self._handle(window, tab.snapshot_id, tab.revision),
            sampled_monotonic_ns=max(now_ns, 0),
            completeness=PARTIAL if blocked_frames else COMPLETE,
            elements=elements,
            source="browser_dom",
            reason=blocked_note,
            total_elements=len(elements),
            returned_elements=len(elements),
            window_title=title,
            app_name="Managed Browser",
            bounds=(0, 0, self.viewport[0], self.viewport[1]),
            extra={
                "url": url,
                "snapshot_revision": tab.revision,
                "tab_id": tab.tab_id,
                "tab_revision": tab.tab_revision,
                "document_id": tab.document_id,
                "document_revision": tab.document_revision,
                "frames": frames_meta,
                "blocked_frames": blocked_frames,
            },
        )

    async def _validate_token(self, token: str | None, tab: _TabState) -> dict:
        """Verify an element token against the target tab's live state.

        A token from another tab/document/frame revision is stale and forces a
        fresh observation; an out-of-scope page drops the temporary session.
        """
        if tab is None or tab.page is None or tab.closed or self._page_closed(tab.page):
            raise DriverUnavailable("the managed browser page is not open")
        if not token or token not in self._tokens:
            raise StaleState("browser element is stale; observe again")
        binding = self._tokens[token]
        if binding.get("page") is not tab.page or binding.get("tab_id") != tab.tab_id:
            raise StaleState("the browser tab changed; observe again")
        if binding.get("tab_revision") != tab.tab_revision:
            self._clear_tab_tokens(tab.tab_id)
            raise StaleState("the browser tab changed; observe again")
        if binding.get("document_revision") != tab.document_revision:
            self._clear_tab_tokens(tab.tab_id)
            raise StaleState("the browser document changed; observe again")
        try:
            state = await self._read_frame_state(tab.page)
        except StaleState:
            self._clear_tab_tokens(tab.tab_id)
            raise
        except Exception as exc:  # noqa: BLE001
            self._clear_tab_tokens(tab.tab_id)
            raise StaleState(
                f"the browser document could not be verified: {type(exc).__name__}"
            ) from exc
        url = str(state.get("url") or "")
        if url and not self._is_allowed(url):
            self.url_policy.denied_events.append(
                {"reason": "action refused: page outside authorized scope", "url": url[:200]}
            )
            await self._drop_session()
            raise Refused("the current page is outside the authorized browser scope")
        frames = state.get("frames") if isinstance(state.get("frames"), list) else []
        main = frames[0] if frames and isinstance(frames[0], dict) else {}
        main_doc = str(main.get("doc_id") or state.get("doc_id") or "")
        self._apply_document_state(tab, main_doc, url)
        if (
            binding.get("document_revision") != tab.document_revision
            or binding.get("document_id") != tab.document_id
        ):
            self._clear_tab_tokens(tab.tab_id)
            raise StaleState("the browser document changed; observe again")
        if url != binding.get("url"):
            self._clear_tab_tokens(tab.tab_id)
            raise StaleState("the browser URL changed; observe again")
        frame_path = binding.get("frame_path") or []
        if frame_path:
            match = None
            for fr in frames:
                if isinstance(fr, dict) and list(fr.get("frame_path") or []) == list(frame_path):
                    match = fr
                    break
            if match is None or str(match.get("doc_id") or "") != str(binding.get("frame_doc_id") or ""):
                self._clear_tab_tokens(tab.tab_id)
                raise StaleState("the browser frame changed; observe again")
        elif str(main_doc) != str(binding.get("document_id") or ""):
            self._clear_tab_tokens(tab.tab_id)
            raise StaleState("the browser document changed; observe again")
        return binding

    async def _locator(self, binding: dict, tab: _TabState):
        if tab is None or tab.page is None or tab.closed or self._page_closed(tab.page):
            raise DriverUnavailable("the managed browser page is not open")
        page = tab.page
        idx = int(binding.get("index", 0))
        frame_path = binding.get("frame_path") or []
        if not frame_path:
            return page.locator(SELECTOR).nth(idx)
        frame = getattr(page, "main_frame", None)
        if frame is None:
            raise StaleState("the browser frame is unavailable; observe again")
        for part in frame_path:
            try:
                iframes = await frame.query_selector_all("iframe, frame")
            except Exception as exc:  # noqa: BLE001
                raise StaleState("the browser frame changed; observe again") from exc
            if not isinstance(part, int) or part < 0 or part >= len(iframes):
                raise StaleState("the browser frame path changed; observe again")
            try:
                nxt = await iframes[part].content_frame()
            except Exception as exc:  # noqa: BLE001
                raise StaleState("the browser frame changed; observe again") from exc
            if nxt is None:
                raise StaleState("the browser frame is not attached; observe again")
            frame = nxt
        return frame.locator(SELECTOR).nth(idx)

    async def invoke(
        self,
        window: WindowKey | None,
        target: dict,
        action: str,
        args: dict,
        *,
        preconditions: dict | None = None,
        session: str | None = None,
    ) -> dict:
        tab = self._resolve_tab(window)
        if tab is None or tab.page is None or tab.closed or self._page_closed(tab.page):
            return {"ok": False, "backend": "browser", "status": "refused", "reason": "the managed browser page is not the target"}
        page = tab.page
        args = args if isinstance(args, dict) else {}
        token = target.get("element_token") if isinstance(target, dict) else None
        if preconditions and isinstance(preconditions.get("tree_revision"), int):
            if int(preconditions["tree_revision"]) != tab.revision:
                raise StaleState("the browser DOM changed; observe again")
        try:
            needs_token = action in ("invoke", "click", "toggle", "set_value", "select") or bool(token)
            binding = await self._validate_token(token, tab) if needs_token else None
            if binding is None:
                cur_url = str(getattr(page, "url", "") or "")
                if cur_url and not self._is_allowed(cur_url):
                    self.url_policy.denied_events.append(
                        {"reason": "action refused: page outside authorized scope", "url": cur_url[:200]}
                    )
                    await self._drop_session()
                    raise Refused("the current page is outside the authorized browser scope")
            if binding is not None and (binding.get("upload") or binding.get("input_type") == "file"):
                if action in ("invoke", "click", "toggle", "set_value", "type_text", "select"):
                    raise Refused("file uploads are not allowed in the managed browser adapter")
            if action in ("invoke", "click", "toggle"):
                loc = await self._locator(binding, tab)
                await loc.click(timeout=4000)
                await self._settle_navigation(tab)
            elif action == "set_value":
                if "value" not in args:
                    raise InvalidArguments("set_value needs args.value")
                loc = await self._locator(binding, tab)
                await loc.fill(str(args.get("value", "")), timeout=4000)
            elif action == "type_text":
                if "text" not in args:
                    raise InvalidArguments("type_text needs args.text")
                if binding is not None:
                    loc = await self._locator(binding, tab)
                    await loc.fill(str(args.get("text", "")), timeout=4000)
                else:
                    await page.keyboard.type(str(args.get("text", "")))
            elif action == "select":
                loc = await self._locator(binding, tab)
                await loc.select_option(str(args.get("value", args.get("option", ""))), timeout=4000)
            elif action == "press_key":
                key = str(args.get("key") or "")
                mods = [str(m) for m in (args.get("modifiers") or [])][:4]
                if not key:
                    raise InvalidArguments("press_key needs args.key")
                await page.keyboard.press("+".join(mods + [key]))
                await self._settle_navigation(tab)
            elif action == "hotkey":
                keys = [str(k) for k in (args.get("keys") or [])][:8]
                if not keys:
                    raise InvalidArguments("hotkey needs args.keys")
                await page.keyboard.press("+".join(keys))
                await self._settle_navigation(tab)
            else:
                raise InvalidArguments(f"action {action!r} is not supported by the managed browser adapter")
            return {"ok": True, "backend": "browser", "status": "sent", "effect": "unknown"}
        except (InvalidArguments, StaleState, DriverUnavailable, Refused):
            raise
        except Exception as exc:  # noqa: BLE001 - a driver error after dispatch may have happened
            name = type(exc).__name__
            if "Timeout" in name:
                return {"ok": False, "backend": "browser", "status": "unknown", "reason": f"browser action timed out: {exc}"[:200]}
            return {"ok": False, "backend": "browser", "status": "failed", "reason": f"{name}: {exc}"[:200]}

    async def _settle_navigation(self, tab: _TabState | None = None) -> None:
        tab = tab if tab is not None else self._active_tab()
        if tab is None or tab.page is None or tab.closed or self._page_closed(tab.page):
            return
        page = tab.page
        try:
            await page.wait_for_load_state("load", timeout=2500)
        except Exception:  # noqa: BLE001 - no navigation happened, or slow page
            pass
        try:
            await page.wait_for_timeout(80)
        except Exception:
            pass
        # Let popup/download/file-chooser guards finish so their outcomes are
        # recorded before the action returns (bounded wait, never hangs).
        await self._drain_background(timeout=2.0)
        # Navigation, redirects and form submits are rechecked after the
        # action, never only at open(): a same-scope click can leave the
        # authorized domains. On violation the whole temporary session is
        # dropped so the unauthorized page can never be observed or acted on.
        try:
            url = str(getattr(page, "url", "") or "")
        except Exception:  # noqa: BLE001
            url = ""
        if not url:
            return
        try:
            self.url_policy.check_navigation(tab.last_url, url)
        except Refused as exc:
            self.url_policy.denied_events.append(
                {"reason": "navigation left the authorized browser scope", "url": url[:200]}
            )
            await self._drop_session()
            raise Refused("navigation left the authorized browser scope; the managed browser session was reset") from exc
        # Re-read document identity after the action: navigation, redirect and
        # same-URL reloads bump the document revision and clear stale tokens.
        state: dict | None = None
        try:
            state = await self._read_frame_state(page)
        except Exception:  # noqa: BLE001 - fall back to URL-only tracking
            state = None
        if state is not None:
            state_url = str(state.get("url") or url)
            if state_url and state_url != url:
                try:
                    self.url_policy.check_navigation(tab.last_url, state_url)
                except Refused as exc:
                    self.url_policy.denied_events.append(
                        {"reason": "navigation left the authorized browser scope", "url": state_url[:200]}
                    )
                    await self._drop_session()
                    raise Refused("navigation left the authorized browser scope; the managed browser session was reset") from exc
                url = state_url
            frames = state.get("frames") if isinstance(state.get("frames"), list) else []
            main = frames[0] if frames and isinstance(frames[0], dict) else {}
            main_doc = str(main.get("doc_id") or state.get("doc_id") or "")
            if main_doc or url:
                self._apply_document_state(tab, main_doc, url)
        tab.last_url = url

    async def verify(
        self,
        window: WindowKey,
        expect: list[dict],
        *,
        timeout_ms: int = 1000,
        session: str | None = None,
    ) -> dict:
        return {"status": "unknown", "raw": {}, "backend": "browser"}


class HybridDriver:
    """Cua Driver for native windows plus the optional managed browser window."""

    def __init__(self, primary: Any, browser: BrowserAdapter | None = None):
        self.primary = primary
        self.browser = browser
        self.generation = getattr(primary, "generation", None) or f"hybrid-{uuid.uuid4().hex[:10]}"
        if self.browser is not None:
            self.browser.generation = self.generation
        caps = getattr(primary, "capabilities", None)
        browser_ok = bool(self.browser is not None and self.browser.available())
        self.capabilities = DriverCapabilities(
            structured=bool(getattr(caps, "structured", True)),
            background=bool(getattr(caps, "background", False)),
            verification=str(getattr(caps, "verification", "none")),
            screenshots=bool(getattr(caps, "screenshots", False)),
            browser=browser_ok,
            launch=bool(getattr(caps, "launch", False)),
            backend="cua+browser" if browser_ok else str(getattr(caps, "backend", "cua")),
        )

    async def start(self) -> None:
        await self.primary.start()
        if self.browser is not None:
            await self.browser.start()

    async def close(self) -> None:
        if self.browser is not None:
            await self.browser.close()
        await self.primary.close()

    @property
    def browser_policy(self):
        return getattr(self.browser, "url_policy", None) if self.browser is not None else None

    def validate_browser_url(self, url: str) -> str:
        if self.browser is None:
            raise DriverUnavailable("managed browser is not configured")
        return self.browser.validate_url(url)

    async def browser_open(self, url: str) -> dict:
        if self.browser is None or not self.browser.available():
            reason = self.browser.unavailable_reason() if self.browser is not None else "managed browser is not configured"
            raise DriverUnavailable(reason)
        return await self.browser.open(url)

    async def list_windows(self, scope: Any = None) -> list[WindowInfo]:
        windows = list(await self.primary.list_windows(scope))
        if self.browser is not None and self.capabilities.browser:
            windows.extend(await self.browser.list_windows(scope))
        return windows

    async def observe_window(self, window: WindowKey, **kwargs: Any) -> WindowObservation:
        if window is not None and getattr(window, "platform", "") == "browser" and self.browser is not None:
            return await self.browser.observe_window(window, **kwargs)
        return await self.primary.observe_window(window, **kwargs)

    async def invoke(self, window: WindowKey | None, target: dict, action: str, args: dict, **kwargs: Any) -> dict:
        if window is not None and getattr(window, "platform", "") == "browser" and self.browser is not None:
            return await self.browser.invoke(window, target, action, args, **kwargs)
        return await self.primary.invoke(window, target, action, args, **kwargs)

    async def verify(self, window: WindowKey, expect: list[dict], **kwargs: Any) -> dict:
        if window is not None and getattr(window, "platform", "") == "browser" and self.browser is not None:
            return await self.browser.verify(window, expect, **kwargs)
        return await self.primary.verify(window, expect, **kwargs)


__all__ = ["ALLOWED_HOSTS", "BrowserAdapter", "BrowserUrlPolicy", "HybridDriver", "browser_executable", "validate_loopback_url"]
