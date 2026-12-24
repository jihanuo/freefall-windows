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


class BrowserAdapter:
    """One managed, isolated browser page exposed as a virtual window."""

    def __init__(
        self,
        *,
        executable_path: str | None = None,
        headless: bool = True,
        profile_root: str | os.PathLike | None = None,
        generation: str | None = None,
        viewport: tuple[int, int] = (1280, 800),
        url_policy: BrowserUrlPolicy | None = None,
    ):
        self.executable_path = executable_path or browser_executable()
        self.url_policy = url_policy or BrowserUrlPolicy()
        self.headless = bool(headless)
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
        self._page: Any = None
        self._profile_dir: Path | None = None
        self._key: WindowKey | None = None
        self._revision = 0
        self._snapshot_id: str | None = None
        self._fingerprint: str | None = None
        self._tokens: dict[str, dict] = {}
        self._last_url = ""
        self._closed = False
        # Document/tab/frame identity binding: observations expose these, and
        # element tokens are bound to them so navigation/redirect/reload/tab
        # changes invalidate stale tokens and force a fresh observation.
        self._tab_id: str | None = None
        self._tab_revision = 0
        self._document_id: str | None = None
        self._document_revision = 0
        self._last_doc_url = ""
        self._doc_check_pending = False
        self._seen_pages: set[int] = set()
        self._background_tasks: set[Any] = set()
        self.popup_events: list[dict] = []
        self.download_events: list[dict] = []
        self.upload_events: list[dict] = []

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
        policy violation drops the whole session so an unauthorized page can
        never be observed or acted on afterwards."""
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
        self._context = None
        self._playwright = None
        self._page = None
        self._key = None
        self._tokens = {}
        self._last_url = ""
        self._tab_id = None
        self._tab_revision = 0
        self._document_id = None
        self._document_revision = 0
        self._last_doc_url = ""
        self._doc_check_pending = False
        self._seen_pages = set()
        if self._profile_dir is not None:
            shutil.rmtree(self._profile_dir, ignore_errors=True)
            self._profile_dir = None

    async def close(self) -> None:
        self._closed = True
        await self._drop_session()

    def validate_url(self, url: str) -> str:
        return self.url_policy.check_url(url)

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
                self._page = pages[0] if pages else await self._context.new_page()
                try:
                    self._context.on("page", self._on_new_page_event)
                    self._page.on("popup", self._on_new_page_event)
                    self._page.on("download", self._on_download)
                    self._page.on("filechooser", self._on_file_chooser)
                    self._page.on("framenavigated", self._on_frame_navigated)
                    self._page.on("close", self._on_page_closed)
                except Exception:  # noqa: BLE001 - listeners are best effort; URL checks still run
                    pass
                self._key = WindowKey(
                    platform="browser",
                    desktop_session="1",
                    pid=0,
                    process_start="managed-browser",
                    native_window_id="managed-page-1",
                    lifecycle=1,
                )
                self._revision = 0
                self._snapshot_id = None
                self._fingerprint = None
                self._tokens = {}
                self._tab_id = f"tab-{uuid.uuid4().hex[:10]}"
                self._tab_revision = 0
                self._document_id = None
                self._document_revision = 0
                self._last_doc_url = ""
                self._doc_check_pending = False
                self._seen_pages = {id(self._page)}
            await self._page.goto(target, wait_until="load", timeout=15000)
            try:
                await self._page.wait_for_timeout(100)
            except Exception:
                pass
            final_url = self._page.url
            try:
                self.url_policy.check_navigation(target, final_url)
            except Refused:
                self.url_policy.denied_events.append(
                    {"reason": "redirect left the authorized browser scope", "url": str(final_url)[:200]}
                )
                await self._drop_session()
                raise
            self._last_url = final_url
            try:
                state = await self._read_frame_state()
                self._apply_document_state(
                    str(state.get("doc_id") or ""), str(state.get("url") or final_url)
                )
            except Exception:  # noqa: BLE001 - identity is confirmed at observe()
                pass
            return {"ok": True, "url": final_url, "title": await self._page.title()}
        except (InvalidArguments, Refused, DriverUnavailable):
            raise
        except Exception as exc:  # noqa: BLE001 - browser launch/navigation failure
            if self._context is not None:
                await self._drop_session()
            raise DriverUnavailable(f"managed browser could not open the page: {type(exc).__name__}: {exc}"[:240]) from exc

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

    async def _read_frame_state(self) -> dict:
        if self._page is None:
            raise DriverUnavailable("the managed browser page is not open")
        data = await self._page.evaluate(_STATE_JS)
        if not isinstance(data, dict):
            raise StaleState("browser document state is unavailable; observe again")
        return data

    def _apply_document_state(self, main_doc_id: str, main_url: str) -> bool:
        """Track main document identity/URL; a change bumps the document
        revision and invalidates all element tokens."""
        doc_id = str(main_doc_id or "")
        url = str(main_url or "")
        if doc_id == (self._document_id or "") and url == (self._last_doc_url or ""):
            if doc_id or url:
                self._doc_check_pending = False
                return False
        if not doc_id and not url and not self._document_id and not self._last_doc_url:
            return False
        self._document_id = doc_id or None
        self._last_doc_url = url
        self._document_revision += 1
        self._tokens = {}
        self._doc_check_pending = False
        return True

    def _on_frame_navigated(self, frame: Any) -> None:
        # Any frame navigation/reload invalidates element tokens; the concrete
        # document revision advances when the new document is verified.
        self._tokens = {}
        try:
            if frame is getattr(self._page, "main_frame", None):
                self._doc_check_pending = True
        except Exception:  # noqa: BLE001
            pass

    def _on_page_closed(self, page: Any) -> None:
        self._tokens = {}
        try:
            if page is self._page:
                self._tab_revision += 1
        except Exception:  # noqa: BLE001
            pass

    def _on_new_page_event(self, page: Any) -> None:
        self._schedule(self._handle_new_page(page))

    async def _handle_new_page(self, page: Any) -> None:
        """Popups/new tabs are never adopted: close them, classifying scope.

        A new tab bumps the tab revision so tokens from the managed tab are
        stale. Unauthorized popups are refused/closed and recorded; same-scope
        popups are also closed safely so the single managed page stays the
        only observable target."""
        if page is None or page is self._page:
            return
        key = id(page)
        if key in self._seen_pages:
            return
        self._seen_pages.add(key)
        self._tab_revision += 1
        self._tokens = {}
        url = ""
        try:
            url = str(page.url or "")
        except Exception:  # noqa: BLE001
            url = ""
        if not url or url == "about:blank":
            deadline = time.monotonic() + 0.9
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
        allowed = bool(url) and self._is_allowed(url)
        if allowed:
            self.popup_events.append({"outcome": "closed", "scope": "authorized", "url": url[:200]})
        else:
            reason = "unauthorized popup closed" if url else "popup with unknown URL closed"
            self.url_policy.denied_events.append({"reason": reason, "url": url[:200]})
            self.popup_events.append({"outcome": "closed", "scope": "unauthorized", "url": url[:200]})
        try:
            await page.close()
        except Exception:  # noqa: BLE001
            pass

    def _on_download(self, download: Any) -> None:
        self._schedule(self._handle_download(download))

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

    def _on_file_chooser(self, chooser: Any) -> None:
        self._schedule(self._handle_file_chooser(chooser))

    async def _handle_file_chooser(self, chooser: Any) -> None:
        """Refuse every upload chooser without reading any user file."""
        url = ""
        try:
            url = str(self._page.url or "") if self._page is not None else ""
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

    async def _drain_background(self, timeout: float = 1.5) -> None:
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
        if self._page is None or self._key is None:
            return []
        try:
            if self._page.is_closed():
                return []
            title = await self._page.title()
            url = self._page.url
        except Exception:  # noqa: BLE001
            return []
        frame_count: int | None = None
        blocked_count = 0
        try:
            state = await self._read_frame_state()
            state_url = str(state.get("url") or url)
            if state_url:
                self._apply_document_state(str(state.get("doc_id") or ""), state_url)
            frames = state.get("frames")
            frame_count = len(frames) if isinstance(frames, list) else 0
            blocked = state.get("blocked_frames")
            blocked_count = len(blocked) if isinstance(blocked, list) else 0
        except Exception:  # noqa: BLE001 - best effort metadata
            pass
        return [
            WindowInfo(
                key=self._key,
                title=f"{title} - Managed Browser" if title else "Managed Browser",
                app_name="Managed Browser",
                bounds=(0, 0, self.viewport[0], self.viewport[1]),
                is_on_screen=True,
                minimized=False,
                z_index=50,
                extra={
                    "url": url,
                    "tab_id": self._tab_id,
                    "tab_revision": self._tab_revision,
                    "document_id": self._document_id,
                    "document_revision": self._document_revision,
                    "frame_count": frame_count,
                    "blocked_frame_count": blocked_count,
                },
            )
        ]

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
        if self._page is None or self._key is None or window.key() != self._key.key():
            return WindowObservation(
                handle=self._handle(window, None, None),
                sampled_monotonic_ns=now_ns,
                completeness=UNAVAILABLE,
                elements=[],
                source="browser",
                reason="the managed browser page is not open",
            )
        try:
            if self._page.is_closed():
                raise RuntimeError("the managed browser page was closed")
            if self._page.url and not self._is_allowed(self._page.url):
                self.url_policy.denied_events.append({"reason": "observation refused: page outside authorized scope", "url": str(self._page.url)[:200]})
                await self._drop_session()
                return WindowObservation(
                    handle=self._handle(window, None, None), sampled_monotonic_ns=now_ns,
                    completeness=UNAVAILABLE, elements=[], source="browser",
                    reason="the current page is outside the authorized browser scope",
                )
            self._last_url = str(self._page.url or self._last_url)
            data = await self._page.evaluate(_COLLECT_JS, SELECTOR)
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
        self._apply_document_state(main_doc_id, url)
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
                self._tab_id,
                self._tab_revision,
                self._document_id,
                self._document_revision,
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
        if self._fingerprint != fingerprint or self._snapshot_id is None:
            self._revision += 1
            self._fingerprint = fingerprint
            self._snapshot_id = f"browser-{self._revision}-{uuid.uuid4().hex[:8]}"
        else:
            # Same DOM: return the same snapshot/tree revision so the
            # environment can take its unchanged fast path.
            pass
        self._tokens = {}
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
                f"b{self._revision}:t{self._tab_revision}:d{self._document_revision}"
                f":f{frame_tag}:{idx}:{(aid or role)[:24]}"
            )
            self._tokens[token] = {
                "page": self._page,
                "tab_id": self._tab_id,
                "tab_revision": self._tab_revision,
                "document_id": self._document_id,
                "document_revision": self._document_revision,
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
            handle=self._handle(window, self._snapshot_id, self._revision),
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
                "snapshot_revision": self._revision,
                "tab_id": self._tab_id,
                "tab_revision": self._tab_revision,
                "document_id": self._document_id,
                "document_revision": self._document_revision,
                "frames": frames_meta,
                "blocked_frames": blocked_frames,
            },
        )

    async def _validate_token(self, token: str | None) -> dict:
        """Verify an element token against the live document/tab/frame state.

        A token from another tab/document/frame revision is stale and forces a
        fresh observation; an out-of-scope page drops the temporary session.
        """
        if self._page is None:
            raise DriverUnavailable("the managed browser page is not open")
        if not token or token not in self._tokens:
            raise StaleState("browser element is stale; observe again")
        binding = self._tokens[token]
        if binding.get("page") is not self._page:
            self._tokens = {}
            raise StaleState("the browser tab changed; observe again")
        if binding.get("tab_id") != self._tab_id or binding.get("tab_revision") != self._tab_revision:
            self._tokens = {}
            raise StaleState("the browser tab changed; observe again")
        if binding.get("document_revision") != self._document_revision:
            self._tokens = {}
            raise StaleState("the browser document changed; observe again")
        try:
            state = await self._read_frame_state()
        except StaleState:
            self._tokens = {}
            raise
        except Exception as exc:  # noqa: BLE001
            self._tokens = {}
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
        self._apply_document_state(main_doc, url)
        if (
            binding.get("document_revision") != self._document_revision
            or binding.get("document_id") != self._document_id
        ):
            self._tokens = {}
            raise StaleState("the browser document changed; observe again")
        if url != binding.get("url"):
            self._tokens = {}
            raise StaleState("the browser URL changed; observe again")
        frame_path = binding.get("frame_path") or []
        if frame_path:
            match = None
            for fr in frames:
                if isinstance(fr, dict) and list(fr.get("frame_path") or []) == list(frame_path):
                    match = fr
                    break
            if match is None or str(match.get("doc_id") or "") != str(binding.get("frame_doc_id") or ""):
                self._tokens = {}
                raise StaleState("the browser frame changed; observe again")
        elif str(main_doc) != str(binding.get("document_id") or ""):
            self._tokens = {}
            raise StaleState("the browser document changed; observe again")
        return binding

    async def _locator(self, binding: dict):
        if self._page is None:
            raise DriverUnavailable("the managed browser page is not open")
        idx = int(binding.get("index", 0))
        frame_path = binding.get("frame_path") or []
        if not frame_path:
            return self._page.locator(SELECTOR).nth(idx)
        frame = getattr(self._page, "main_frame", None)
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
        if self._page is None or self._key is None or window is None or window.key() != self._key.key():
            return {"ok": False, "backend": "browser", "status": "refused", "reason": "the managed browser page is not the target"}
        args = args if isinstance(args, dict) else {}
        token = target.get("element_token") if isinstance(target, dict) else None
        if preconditions and isinstance(preconditions.get("tree_revision"), int):
            if int(preconditions["tree_revision"]) != self._revision:
                raise StaleState("the browser DOM changed; observe again")
        try:
            needs_token = action in ("invoke", "click", "toggle", "set_value", "select") or bool(token)
            binding = await self._validate_token(token) if needs_token else None
            if binding is None:
                cur_url = str(getattr(self._page, "url", "") or "")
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
                loc = await self._locator(binding)
                await loc.click(timeout=4000)
                await self._settle_navigation()
            elif action == "set_value":
                if "value" not in args:
                    raise InvalidArguments("set_value needs args.value")
                loc = await self._locator(binding)
                await loc.fill(str(args.get("value", "")), timeout=4000)
            elif action == "type_text":
                if "text" not in args:
                    raise InvalidArguments("type_text needs args.text")
                if binding is not None:
                    loc = await self._locator(binding)
                    await loc.fill(str(args.get("text", "")), timeout=4000)
                else:
                    await self._page.keyboard.type(str(args.get("text", "")))
            elif action == "select":
                loc = await self._locator(binding)
                await loc.select_option(str(args.get("value", args.get("option", ""))), timeout=4000)
            elif action == "press_key":
                key = str(args.get("key") or "")
                mods = [str(m) for m in (args.get("modifiers") or [])][:4]
                if not key:
                    raise InvalidArguments("press_key needs args.key")
                await self._page.keyboard.press("+".join(mods + [key]))
                await self._settle_navigation()
            elif action == "hotkey":
                keys = [str(k) for k in (args.get("keys") or [])][:8]
                if not keys:
                    raise InvalidArguments("hotkey needs args.keys")
                await self._page.keyboard.press("+".join(keys))
                await self._settle_navigation()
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

    async def _settle_navigation(self) -> None:
        try:
            await self._page.wait_for_load_state("load", timeout=2500)
        except Exception:  # noqa: BLE001 - no navigation happened, or slow page
            pass
        try:
            await self._page.wait_for_timeout(80)
        except Exception:
            pass
        # Let popup/download/file-chooser guards finish so their outcomes are
        # recorded before the action returns (bounded wait, never hangs).
        await self._drain_background(timeout=1.5)
        # Navigation, redirects and form submits are rechecked after the
        # action, never only at open(): a same-scope click can leave the
        # authorized domains. On violation the whole temporary session is
        # dropped so the unauthorized page can never be observed or acted on.
        page = self._page
        if page is None:
            return
        try:
            url = str(getattr(page, "url", "") or "")
        except Exception:  # noqa: BLE001
            url = ""
        if not url:
            return
        try:
            self.url_policy.check_navigation(self._last_url, url)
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
            state = await self._read_frame_state()
        except Exception:  # noqa: BLE001 - fall back to URL-only tracking
            state = None
        if state is not None:
            state_url = str(state.get("url") or url)
            if state_url and state_url != url:
                try:
                    self.url_policy.check_navigation(self._last_url, state_url)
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
                self._apply_document_state(main_doc, url)
        self._last_url = url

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
