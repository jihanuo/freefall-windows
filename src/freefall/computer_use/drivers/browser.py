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

import importlib.util
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..contracts import (
    COMPLETE,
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
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0';
  };
  const textOf = (el) => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const nodes = Array.from(document.querySelectorAll(selector));
  const out = [];
  for (let i = 0; i < nodes.length; i++) {
    const el = nodes[i];
    if (!visible(el)) continue;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    let role = 'Button';
    if (tag === 'input') {
      if (type === 'checkbox') role = 'CheckBox';
      else if (type === 'radio') role = 'RadioButton';
      else if (type === 'button' || type === 'submit' || type === 'reset') role = 'Button';
      else role = 'Edit';
    } else if (tag === 'textarea') role = 'Edit';
    else if (tag === 'select') role = 'ComboBox';
    else if (tag === 'a') role = 'Link';
    else if (tag === 'output' || el.getAttribute('role') === 'status' || el.hasAttribute('aria-live') || el.hasAttribute('data-testid')) role = 'Text';
    let label = el.getAttribute('aria-label') || '';
    if (!label && el.id) {
      const lab = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (lab) label = textOf(lab);
    }
    if (!label && el.getAttribute('placeholder')) label = el.getAttribute('placeholder');
    if (!label && el.getAttribute('title')) label = el.getAttribute('title');
    if (!label && (role === 'Edit' || role === 'ComboBox')) label = el.getAttribute('name') || '';
    if (!label && role === 'Text') label = el.id || el.getAttribute('data-testid') || el.getAttribute('role') || 'Text';
    if (!label) label = textOf(el);
    if (!label && tag === 'input') label = el.value || '';
    const r = el.getBoundingClientRect();
    const checked = (type === 'checkbox' || type === 'radio') ? !!el.checked : null;
    const value = (role === 'Edit' || role === 'ComboBox') ? String(el.value ?? '')
      : (role === 'Text') ? textOf(el).slice(0, 500)
      : (checked !== null ? (checked ? 'true' : 'false') : null);
    out.push({
      index: i,
      tag,
      inputType: type,
      role,
      name: String(label || '').trim().slice(0, 120),
      automation_id: String(el.id || el.getAttribute('name') || el.getAttribute('data-testid') || '').slice(0, 80),
      enabled: !el.disabled,
      value,
      secure: type === 'password' || /password|passcode|secret|密码/i.test(String(label || '')),
      checked,
      frame: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
      actions: (role === 'Edit') ? ['set_value', 'type_text']
        : (role === 'ComboBox') ? ['select', 'set_value']
        : (role === 'CheckBox' || role === 'RadioButton') ? ['toggle', 'invoke']
        : (role === 'Text') ? []
        : ['invoke'],
    });
    if (out.length >= 400) break;
  }
  return { url: location.href, title: document.title, elements: out };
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
    ):
        self.executable_path = executable_path or browser_executable()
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
        self._tokens: dict[str, int] = {}
        self._last_url = ""
        self._closed = False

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

    async def close(self) -> None:
        self._closed = True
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
        if self._profile_dir is not None:
            shutil.rmtree(self._profile_dir, ignore_errors=True)
            self._profile_dir = None

    async def open(self, url: str) -> dict:
        target = validate_loopback_url(url)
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
                self._playwright = await async_playwright().start()
                self._context = await self._playwright.chromium.launch_persistent_context(
                    str(self._profile_dir),
                    executable_path=str(self.executable_path),
                    headless=self.headless,
                    viewport={"width": self.viewport[0], "height": self.viewport[1]},
                    args=["--no-first-run", "--disable-features=Translate"],
                )
                pages = getattr(self._context, "pages", None) or []
                self._page = pages[0] if pages else await self._context.new_page()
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
            await self._page.goto(target, wait_until="load", timeout=15000)
            try:
                await self._page.wait_for_timeout(100)
            except Exception:
                pass
            self._last_url = self._page.url
            return {"ok": True, "url": self._page.url, "title": await self._page.title()}
        except (InvalidArguments, Refused, DriverUnavailable):
            raise
        except Exception as exc:  # noqa: BLE001 - browser launch/navigation failure
            if self._context is not None:
                await self.close()
            raise DriverUnavailable(f"managed browser could not open the page: {type(exc).__name__}: {exc}"[:240]) from exc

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
        return [
            WindowInfo(
                key=self._key,
                title=f"{title} - Managed Browser" if title else "Managed Browser",
                app_name="Managed Browser",
                bounds=(0, 0, self.viewport[0], self.viewport[1]),
                is_on_screen=True,
                minimized=False,
                z_index=50,
                extra={"url": url},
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
        fingerprint = repr(
            (
                url,
                title,
                [(e.get("index"), e.get("role"), e.get("automation_id"), e.get("name"), e.get("value"), e.get("checked"), e.get("enabled"), e.get("frame")) for e in raw],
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
        for row, item in enumerate(raw):
            idx = int(item.get("index", row))
            role = str(item.get("role") or "Button")
            name = str(item.get("name") or "")
            aid = str(item.get("automation_id") or "")
            token = f"b{self._revision}:{idx}:{(aid or role)[:24]}"
            self._tokens[token] = idx
            value = item.get("value")
            secure = bool(item.get("secure")) or looks_password_field({"name": name, "role": role, "is_password": bool(item.get("secure")), "secure": bool(item.get("secure"))})
            if secure:
                value = None
            elements.append(
                {
                    "row": row,
                    "element_token": token,
                    "role": role,
                    "name": name,
                    "automation_id": aid or None,
                    "enabled": bool(item.get("enabled", True)),
                    "selected": bool(item.get("checked")) if item.get("checked") is not None else None,
                    "actions": list(item.get("actions") or []),
                    "frame": tuple(int(v) for v in (item.get("frame") or [0, 0, 0, 0])),
                    "depth": 2,
                    "parent_row": None,
                    "value": value if isinstance(value, str) else None,
                    "secure": secure,
                    "checked": item.get("checked"),
                }
            )
        return WindowObservation(
            handle=self._handle(window, self._snapshot_id, self._revision),
            sampled_monotonic_ns=max(now_ns, 0),
            completeness=COMPLETE,
            elements=elements,
            source="browser_dom",
            reason=None,
            total_elements=len(elements),
            returned_elements=len(elements),
            window_title=title,
            app_name="Managed Browser",
            bounds=(0, 0, self.viewport[0], self.viewport[1]),
            extra={"url": url, "snapshot_revision": self._revision},
        )

    def _locator(self, token: str | None):
        if self._page is None:
            raise DriverUnavailable("the managed browser page is not open")
        if not token or token not in self._tokens:
            raise StaleState("browser element is stale; observe again")
        idx = self._tokens[token]
        return self._page.locator(SELECTOR).nth(idx)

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
            if action in ("invoke", "click", "toggle"):
                loc = self._locator(token)
                await loc.click(timeout=4000)
                await self._settle_navigation()
            elif action == "set_value":
                if "value" not in args:
                    raise InvalidArguments("set_value needs args.value")
                loc = self._locator(token)
                await loc.fill(str(args.get("value", "")), timeout=4000)
            elif action == "type_text":
                if "text" not in args:
                    raise InvalidArguments("type_text needs args.text")
                if token:
                    loc = self._locator(token)
                    await loc.fill(str(args.get("text", "")), timeout=4000)
                else:
                    await self._page.keyboard.type(str(args.get("text", "")))
            elif action == "select":
                loc = self._locator(token)
                await loc.select_option(str(args.get("value", args.get("option", ""))), timeout=4000)
            elif action == "press_key":
                key = str(args.get("key") or "")
                mods = [str(m) for m in (args.get("modifiers") or [])][:4]
                if not key:
                    raise InvalidArguments("press_key needs args.key")
                await self._page.keyboard.press("+".join(mods + [key]))
            elif action == "hotkey":
                keys = [str(k) for k in (args.get("keys") or [])][:8]
                if not keys:
                    raise InvalidArguments("hotkey needs args.keys")
                await self._page.keyboard.press("+".join(keys))
            else:
                raise InvalidArguments(f"action {action!r} is not supported by the managed browser adapter")
            return {"ok": True, "backend": "browser", "status": "sent", "effect": "unknown"}
        except (InvalidArguments, StaleState, DriverUnavailable):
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


__all__ = ["ALLOWED_HOSTS", "BrowserAdapter", "HybridDriver", "browser_executable", "validate_loopback_url"]
