"""Cua Driver adapter: a stdio MCP client over the locked driver contract.

The driver is the external ``cua-driver`` binary (v0.82.1, MIT) started as
``cua-driver mcp --text-only``: no image content is ever sent to the MCP
client, and structured reads use ``get_window_state`` with
``tree_format: "elements"`` and ``include_screenshot: false``. The adapter
speaks the project's own ``ComputerDriver`` contract; the raw MCP tool names
never leak into the gateway.

One long-lived MCP session runs inside a dedicated worker task so the async
context managers stay in one task for their whole life (MCP SDK's stdio
client cannot be entered and exited from different tasks). Calls submit to a
queue and await a future.

Pinned contract: required tool names and the argument shape we rely on. A
driver whose ``tools/list`` is missing a required tool fails startup with
``DriverContractMismatch`` instead of silently degrading.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from typing import Any

from ..contracts import (
    COMPLETE,
    PARTIAL,
    UNAVAILABLE,
    DriverCapabilities,
    DriverContractMismatch,
    DriverTimeout,
    DriverUnavailable,
    InvalidArguments,
    Refused,
    SnapshotHandle,
    StaleState,
    WindowInfo,
    WindowKey,
    WindowObservation,
    looks_password_field,
)

DEFAULT_ARGS = ("mcp", "--text-only")
REQUIRED_TOOLS = (
    "list_windows",
    "get_window_state",
    "click",
    "set_value",
    "type_text",
    "press_key",
    "hotkey",
    "scroll",
    "verify_state",
    "launch_app",
    "list_apps",
)
DRIVER_VERSION = "0.82.1"


def _extra_env_clean(env: dict[str, str] | None = None) -> dict[str, str]:
    """Child environment: no model keys, no other brands' tokens.

    The driver needs only the Windows system environment; everything that
    looks like a credential is dropped before it reaches the child."""
    source = dict(os.environ if env is None else env)
    dropped = []
    for key in source:
        upper = key.upper()
        if any(marker in upper for marker in ("API_KEY", "TOKEN", "PASSWORD", "SECRET")):
            dropped.append(key)
    for key in dropped:
        source.pop(key, None)
    return source


def discover_cua_driver() -> str | None:
    """Find ``cua-driver``: explicit env, PATH, near the app, usual folders."""
    for name in ("FREEFALL_CUA_DRIVER_BIN", "AIVELA_CUA_DRIVER_BIN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    found = shutil.which("cua-driver") or shutil.which("cua-driver.exe")
    if found:
        return found
    candidates: list[str] = []
    try:
        exe = os.path.abspath(sys.executable)
        here = os.path.dirname(exe)
        candidates.extend(
            [
                os.path.join(here, "cua-driver.exe"),
                os.path.join(here, "cua-driver", "cua-driver.exe"),
                os.path.join(here, "resources", "cua-driver.exe"),
                os.path.join(os.path.dirname(here), "cua-driver", "cua-driver.exe"),
            ]
        )
    except OSError:
        pass
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        candidates.extend(
            [
                os.path.join(local, "Programs", "cua-driver", "cua-driver.exe"),
                os.path.join(local, "cua-driver", "cua-driver.exe"),
            ]
        )
    home = os.path.expanduser("~")
    candidates.extend(
        [
            os.path.join(home, ".cua-driver", "bin", "cua-driver.exe"),
            os.path.join(home, ".cua-driver", "cua-driver.exe"),
            os.path.join(home, ".local", "bin", "cua-driver.exe"),
        ]
    )
    # Development installs under D:\tools\cua-driver-<version> (the pinned
    # layout this repo's acceptance scripts use).
    for root in ("D:\\tools", os.path.join(home, "tools")):
        try:
            if os.path.isdir(root):
                for name in sorted(os.listdir(root), reverse=True):
                    if name.startswith("cua-driver"):
                        candidate = os.path.join(root, name, "cua-driver.exe")
                        if os.path.isfile(candidate):
                            return candidate
        except OSError:
            pass
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


# ------------------------------------------------------------------ process identity


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


def process_identity(pid: int) -> tuple[str, str]:
    """(process creation time, session id) for a pid, or conservative zeros.

    Used only as a window identity fence; a failure to query never guesses a
    different identity, it returns ``("0", "")`` and the caller treats the
    process start as unknown (window identity still includes pid + hwnd)."""
    if sys.platform != "win32":
        return ("0", "")
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ("0", "")
        try:
            creation = _FILETIME()
            exit_time = _FILETIME()
            kernel_time = _FILETIME()
            user_time = _FILETIME()
            ok = kernel32.GetProcessTimes(
                ctypes.c_void_p(handle),
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            )
            start = "0"
            if ok:
                start = str((int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime))
            session = ctypes.c_uint32(0)
            sid = ""
            if kernel32.ProcessIdToSessionId(ctypes.c_uint32(int(pid)), ctypes.byref(session)):
                sid = str(int(session.value))
            return (start, sid)
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    except Exception:  # noqa: BLE001 - identity is best effort, never a crash
        return ("0", "")


# ------------------------------------------------------------------ result parsing


def _result_json(result: Any) -> dict:
    """Normalise an MCP CallToolResult to the driver's JSON object.

    The driver returns ``structuredContent`` for structured tools; older
    entry points put JSON text in the first content block. Anything else is
    rejected rather than guessed."""
    sc = getattr(result, "structuredContent", None)
    if isinstance(sc, dict):
        return sc
    for block in getattr(result, "content", None) or []:
        if getattr(block, "type", "") == "text":
            text = (getattr(block, "text", "") or "").strip()
            if text.startswith("{"):
                try:
                    parsed = json.loads(text)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    return parsed
    if getattr(result, "isError", False):
        raise Refused("the driver refused the call")
    raise Refused("the driver answered in an unknown shape")


def _frame_tuple(frame: Any) -> tuple[int, int, int, int] | None:
    if isinstance(frame, dict):
        try:
            return (int(frame["x"]), int(frame["y"]), int(frame["w"]), int(frame["h"]))
        except (KeyError, TypeError, ValueError):
            return None
    if isinstance(frame, (list, tuple)) and len(frame) == 4:
        try:
            return tuple(int(v) for v in frame)  # type: ignore[return-value]
        except (TypeError, ValueError):
            return None
    return None


def normalize_element(raw: dict) -> dict:
    """One driver element -> the environment's neutral element dict.

    Keeps the driver's snapshot-local ``row`` and ``element_token``; the
    environment later assigns long-lived ``entity_id`` values. A password-like
    element loses its value here (second fence)."""
    if not isinstance(raw, dict):
        return {}
    role = str(raw.get("role") or "")
    label = raw.get("label") or raw.get("name")
    secure = looks_password_field(raw)
    value = raw.get("value")
    if secure:
        value = None
    elif isinstance(value, str):
        value = value[:2000]
    actions = raw.get("actions") or raw.get("available_actions") or []
    actions = [str(a) for a in actions if isinstance(a, str)][:32]
    out: dict[str, Any] = {
        "row": raw.get("element_index") if isinstance(raw.get("element_index"), int) else raw.get("row"),
        "element_token": raw.get("element_token") if isinstance(raw.get("element_token"), str) else None,
        "role": role,
        "name": str(label) if label is not None else None,
        "automation_id": raw.get("automation_id") if isinstance(raw.get("automation_id"), str) else None,
        "enabled": raw.get("enabled") if isinstance(raw.get("enabled"), bool) else None,
        "selected": raw.get("selected") if isinstance(raw.get("selected"), bool) else None,
        "actions": actions,
        "frame": _frame_tuple(raw.get("frame")),
        "depth": raw.get("depth") if isinstance(raw.get("depth"), int) else None,
        "parent_row": raw.get("parent_index") if isinstance(raw.get("parent_index"), int) else None,
        "value": value if isinstance(value, str) else None,
        "secure": secure,
    }
    for key in ("checked", "expanded", "toggled", "toggle_state", "is_password", "layer"):
        if key in raw and raw.get(key) is not None:
            out[key] = raw.get(key)
    return out


def drop_frame_host_duplicates(windows: list[WindowInfo]) -> list[WindowInfo]:
    """Hide UWP ApplicationFrameHost frames when the hosted app window with
    the same title is present. Cua lists both the frame and the app window;
    exposing both makes a model pick the empty frame window and turn the real
    app window stale. A frame without a matching app window is kept."""
    app_titles = {
        (w.title or "").strip().casefold()
        for w in windows
        if "applicationframehost" not in (w.app_name or "").casefold() and (w.title or "").strip()
    }
    return [
        w
        for w in windows
        if not (
            "applicationframehost" in (w.app_name or "").casefold()
            and (w.title or "").strip().casefold() in app_titles
        )
    ]


class CuaDriver:
    """The Cua Driver as a ``ComputerDriver`` over stdio MCP."""

    def __init__(
        self,
        command: str | None = None,
        *,
        args: tuple[str, ...] = DEFAULT_ARGS,
        session_label: str = "aivela",
        generation: str | None = None,
        call_timeout_s: float = 20.0,
        env: dict[str, str] | None = None,
    ):
        resolved = (command or "").strip() or discover_cua_driver()
        if not resolved:
            raise DriverUnavailable(
                "Cua Driver was not found: install cua-driver 0.82.1 or set FREEFALL_CUA_DRIVER_BIN"
            )
        self.command = resolved
        self.args = list(args)
        self.session_label = session_label
        self.generation = generation or f"cua-{DRIVER_VERSION}-{uuid.uuid4().hex[:10]}"
        self.call_timeout_s = float(call_timeout_s)
        self._env = _extra_env_clean(env)
        self.capabilities = DriverCapabilities(
            structured=True,
            background=True,
            verification="readback",
            screenshots=False,  # --text-only: no image block reaches this client
            # browser_* tools exist in the driver surface, but this adapter does
            # not wire them in this round (WP6 gap; see docs/v2 D09).
            browser=False,
            launch=True,
            backend="cua",
        )
        self.driver_version: str | None = None
        self.tools_digest: str | None = None
        self._queue: asyncio.Queue | None = None
        self._worker: asyncio.Task | None = None
        self._ready: asyncio.Event | None = None
        self._start_error: BaseException | None = None
        self._live: dict[tuple[int, int], WindowKey] = {}
        self._lifecycle: dict[tuple[int, int], int] = {}
        self._closed = False

    # ------------------------------------------------------------------ life
    async def start(self) -> None:
        if self._worker is not None:
            return
        loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue()
        self._ready = asyncio.Event()
        self._start_error = None
        self._loop = loop
        self._worker = asyncio.create_task(self._run(), name="cua-driver-mcp")
        await self._ready.wait()
        if self._start_error is not None:
            err = self._start_error
            self._start_error = None
            await self._stop_worker()
            if isinstance(err, DriverUnavailable | DriverContractMismatch):
                raise err
            raise DriverUnavailable(f"Cua Driver could not start: {err}") from err

    async def _stop_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            if not worker.done():
                try:
                    await self._queue.put(None)  # type: ignore[union-attr]
                except Exception:  # noqa: BLE001
                    worker.cancel()
            try:
                async with asyncio.timeout(8.0):
                    await worker
            except (TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                worker.cancel()
                try:
                    await worker
                except BaseException:  # noqa: BLE001
                    pass

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._queue is not None:
            try:
                self._queue.put_nowait(None)
            except Exception:  # noqa: BLE001
                pass
        worker, self._worker = self._worker, None
        if worker is not None:
            try:
                async with asyncio.timeout(8.0):
                    await worker
            except (TimeoutError, asyncio.CancelledError):
                worker.cancel()
                try:
                    await worker
                except BaseException:  # noqa: BLE001
                    pass
        self._closed = True

    async def _run(self) -> None:
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except Exception as exc:  # noqa: BLE001
            self._start_error = DriverUnavailable(f"the MCP client SDK is not available: {exc}")
            self._ready.set()  # type: ignore[union-attr]
            return
        params = StdioServerParameters(command=self.command, args=self.args, env=self._env)
        try:
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    self._validate_contract(tools)
                    self._ready.set()  # type: ignore[union-attr]
                    while True:
                        item = await self._queue.get()  # type: ignore[union-attr]
                        if item is None:
                            break
                        future, tool, arguments = item
                        try:
                            result = await session.call_tool(tool, arguments)
                            if not future.done():
                                future.set_result(result)
                        except Exception as exc:  # noqa: BLE001 - answer every waiter
                            if not future.done():
                                future.set_exception(exc)
        except asyncio.CancelledError:
            if self._ready is not None and not self._ready.is_set():
                self._start_error = DriverUnavailable("Cua Driver start was cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced to start()/waiting calls
            if self._ready is not None and not self._ready.is_set():
                self._start_error = exc
            self._start_error = self._start_error or exc
            if self._ready is not None:
                self._ready.set()

    def _validate_contract(self, tools: Any) -> None:
        names: dict[str, Any] = {}
        info = getattr(tools, "tools", tools) or []
        server_info = None
        for t in info:
            name = getattr(t, "name", None)
            if isinstance(name, str):
                names[name] = getattr(t, "inputSchema", None) or getattr(t, "input_schema", None)
        missing = [name for name in REQUIRED_TOOLS if name not in names]
        if missing:
            raise DriverContractMismatch(
                f"the Cua Driver surface is missing required tools: {', '.join(missing)}"
            )
        digest = hashlib.sha256(
            json.dumps({k: names[k] for k in REQUIRED_TOOLS}, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:32]
        self.tools_digest = digest
        self.driver_version = DRIVER_VERSION

    async def _call(self, tool: str, arguments: dict | None = None) -> dict:
        if self._worker is None or self._queue is None:
            raise DriverUnavailable("the Cua Driver is not started")
        if self._worker.done():
            raise DriverUnavailable("the Cua Driver session ended")
        future: asyncio.Future = self._loop.create_future()
        await self._queue.put((future, tool, arguments or {}))
        try:
            async with asyncio.timeout(self.call_timeout_s):
                result = await future
        except TimeoutError as exc:
            future.cancel()
            raise DriverTimeout(f"the Cua Driver did not answer {tool} in {self.call_timeout_s:.0f}s") from exc
        return _result_json(result)

    # ------------------------------------------------------------- drivers API
    def _key_for(self, pid: int, window_id: int, session_id: str | None = None) -> WindowKey:
        start, sid = process_identity(pid)
        if not sid and session_id:
            sid = session_id
        pair = (int(pid), int(window_id))
        existing = self._live.get(pair)
        if existing is not None and existing.process_start == start:
            return existing
        if not start:
            start = "0"
        lifecycle = self._lifecycle.get(pair, 0) + 1 if existing is not None else self._lifecycle.get(pair, 0) + 1
        self._lifecycle[pair] = lifecycle
        key = WindowKey(
            platform="windows" if sys.platform == "win32" else sys.platform,
            desktop_session=sid or "unknown",
            pid=int(pid),
            process_start=start,
            native_window_id=str(int(window_id)),
            lifecycle=lifecycle,
        )
        self._live[pair] = key
        return key

    async def list_windows(self, scope: Any = None) -> list[WindowInfo]:
        data = await self._call("list_windows", {})
        rows = data.get("windows")
        if not isinstance(rows, list):
            raise Refused("list_windows answered without windows")
        present: set[tuple[int, int]] = set()
        out: list[WindowInfo] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                pid = int(row.get("pid"))
                window_id = int(row.get("window_id"))
            except (TypeError, ValueError):
                continue
            present.add((pid, window_id))
            key = self._key_for(pid, window_id)
            bounds = row.get("bounds") if isinstance(row.get("bounds"), dict) else None
            rect = None
            if bounds:
                try:
                    rect = (int(bounds.get("x", 0)), int(bounds.get("y", 0)), int(bounds.get("width", 0)), int(bounds.get("height", 0)))
                except (TypeError, ValueError):
                    rect = None
            out.append(
                WindowInfo(
                    key=key,
                    title=str(row.get("title") or ""),
                    app_name=str(row.get("app_name") or ""),
                    bounds=rect,
                    is_on_screen=bool(row.get("is_on_screen", True)),
                    minimized=bool(row.get("minimized", False)),
                    z_index=row.get("z_index") if isinstance(row.get("z_index"), int) else None,
                )
            )
        # Windows that vanished are no longer live: a reappearing handle gets
        # a new lifecycle and invalidates old tokens.
        for pair in list(self._live):
            if pair not in present:
                self._live.pop(pair, None)
        return drop_frame_host_duplicates(out)

    async def observe_window(
        self,
        window: WindowKey,
        *,
        query: str | None = None,
        max_elements: int | None = None,
        since: str | None = None,
        session: str | None = None,
    ) -> WindowObservation:
        args: dict[str, Any] = {
            "pid": int(window.pid),
            "window_id": int(window.native_window_id),
            "include_screenshot": False,
            "tree_format": "elements",
            "session": session or self.session_label,
        }
        if query:
            args["query"] = str(query)[:200]
        if max_elements is not None:
            args["max_elements"] = max(1, min(int(max_elements), 5000))
        if since:
            args["since"] = since
        data = await self._call("get_window_state", args)
        if data.get("status") == "refused" or isinstance(data.get("refusal"), dict):
            refusal = data.get("refusal") if isinstance(data.get("refusal"), dict) else {}
            reason = str(refusal.get("message") or refusal.get("code") or "observation refused")[:200]
            handle = SnapshotHandle("cua", self.generation, window, None, None)
            return WindowObservation(
                handle=handle,
                sampled_monotonic_ns=time.monotonic_ns(),
                completeness=UNAVAILABLE,
                elements=[],
                source="cua",
                reason=reason,
            )
        raw_elements = data.get("elements")
        elements = [normalize_element(e) for e in raw_elements if isinstance(e, dict)] if isinstance(raw_elements, list) else []
        complete = bool(data.get("elements_complete")) and not bool(data.get("truncated"))
        total = data.get("total_element_count")
        returned = data.get("returned_element_count")
        if complete and isinstance(total, int) and isinstance(returned, int) and returned < total:
            complete = False
        reason = None
        if not complete:
            reason = str(
                data.get("degraded_reason") or data.get("truncation_reason") or "the window tree read was incomplete"
            )[:200]
        bounds = None
        wb = data.get("window_bounds")
        if isinstance(wb, dict):
            try:
                bounds = (int(wb.get("x", 0)), int(wb.get("y", 0)), int(wb.get("w", wb.get("width", 0))), int(wb.get("h", wb.get("height", 0))))
            except (TypeError, ValueError):
                bounds = None
        handle = SnapshotHandle(
            backend="cua",
            driver_generation=self.generation,
            window=window,
            snapshot_id=data.get("snapshot_id") if isinstance(data.get("snapshot_id"), str) else None,
            tree_revision=data.get("ui_tree_revision"),
        )
        return WindowObservation(
            handle=handle,
            sampled_monotonic_ns=time.monotonic_ns(),
            completeness=COMPLETE if complete else PARTIAL,
            elements=elements,
            source="cua_uia",
            reason=reason,
            total_elements=total if isinstance(total, int) else len(elements),
            returned_elements=returned if isinstance(returned, int) else len(elements),
            window_title=str(data.get("window_title")) if isinstance(data.get("window_title"), str) else None,
            app_name=str(data.get("app_name")) if isinstance(data.get("app_name"), str) else None,
            bounds=bounds,
            extra={
                k: data.get(k)
                for k in ("degraded", "truncated", "truncation_reason", "timeout_ms")
                if k in data
            },
        )

    async def invoke(
        self,
        window: WindowKey,
        target: dict,
        action: str,
        args: dict,
        *,
        preconditions: dict | None = None,
        session: str | None = None,
    ) -> dict:
        preconditions = preconditions or {}
        args = args if isinstance(args, dict) else {}
        common: dict[str, Any] = {"session": session or self.session_label}
        rev = preconditions.get("tree_revision")
        if rev is not None:
            common["ui_tree_revision"] = rev
        token = target.get("element_token") if isinstance(target, dict) else None
        if window is not None:
            pid = int(window.pid)
            wid = int(window.native_window_id)
        else:
            pid = None
            wid = None

        if action in ("invoke", "click", "select", "toggle", "expand"):
            if not token:
                raise InvalidArguments(f"{action} needs an element token")
            payload = dict(common)
            payload["element_token"] = token
            if action in ("select", "toggle", "expand"):
                payload["action"] = action
            tool = "click"
        elif action == "set_value":
            if not token:
                raise InvalidArguments("set_value needs an element token")
            if "value" not in args:
                raise InvalidArguments("set_value needs args.value")
            payload = dict(common, element_token=token, value=str(args.get("value", "")))
            tool = "set_value"
        elif action == "type_text":
            if "text" not in args:
                raise InvalidArguments("type_text needs args.text")
            payload = dict(common, text=str(args.get("text", "")), pid=pid, window_id=wid)
            if token:
                payload["element_token"] = token
            else:
                payload.pop("ui_tree_revision", None)
            tool = "type_text"
        elif action == "press_key":
            if "key" not in args:
                raise InvalidArguments("press_key needs args.key")
            payload = dict(common, key=str(args.get("key", "")), pid=pid, window_id=wid)
            if args.get("modifiers"):
                payload["modifiers"] = [str(m) for m in args.get("modifiers")][:4]
            tool = "press_key"
        elif action == "hotkey":
            keys = args.get("keys")
            if not isinstance(keys, list) or not keys:
                raise InvalidArguments("hotkey needs args.keys: a non-empty list")
            payload = dict(common, keys=[str(k) for k in keys][:8], pid=pid, window_id=wid)
            tool = "hotkey"
        elif action == "scroll":
            direction = str(args.get("direction") or "down")
            payload = dict(common, direction=direction, pid=pid, window_id=wid)
            if args.get("amount") is not None:
                payload["amount"] = int(args.get("amount"))
            if args.get("by"):
                payload["by"] = str(args.get("by"))
            tool = "scroll"
        elif action == "launch":
            payload = dict(common)
            if args.get("path"):
                payload["path"] = str(args.get("path"))
            elif args.get("name"):
                payload["name"] = str(args.get("name"))
            else:
                raise InvalidArguments("launch needs args.name or args.path")
            extra = args.get("additional_arguments")
            if isinstance(extra, list) and extra:
                payload["additional_arguments"] = [str(a) for a in extra][:8]
            if args.get("start_minimized") is True:
                payload["start_minimized"] = True
            tool = "launch_app"
        else:
            raise InvalidArguments(f"action {action!r} is not supported")

        try:
            data = await self._call(tool, payload)
        except DriverTimeout as exc:
            return {"ok": False, "backend": "cua", "status": "unknown", "reason": str(exc)}
        if isinstance(data.get("refusal"), dict) or data.get("status") == "refused":
            refusal = data.get("refusal") if isinstance(data.get("refusal"), dict) else {}
            code = str(refusal.get("code") or "refused")
            message = str(refusal.get("message") or refusal.get("reason") or "the driver refused the action")[:300]
            if code == "stale_revision":
                raise StaleState(message)
            return {
                "ok": False,
                "backend": "cua",
                "status": "refused",
                "code": code,
                "reason": message,
                "raw": data,
            }
        return {
            "ok": True,
            "backend": "cua",
            "status": "sent",
            "effect": data.get("effect"),
            "route": data.get("route"),
            "delivery": data.get("delivery"),
            "summary": data.get("summary"),
            "hint": data.get("hint"),
            "raw": data,
        }

    async def verify(
        self,
        window: WindowKey,
        expect: list[dict],
        *,
        timeout_ms: int = 1000,
        session: str | None = None,
    ) -> dict:
        payload = {
            "pid": int(window.pid),
            "window_id": int(window.native_window_id),
            "expect": expect,
            "include_screenshot": False,
            "timeout_ms": max(0, min(int(timeout_ms), 10000)),
            "stable_samples": 1,
            "session": session or self.session_label,
        }
        data = await self._call("verify_state", payload)
        status = data.get("status")
        if status not in ("satisfied", "unsatisfied", "unknown"):
            status = "unknown"
        return {"status": status, "raw": data, "backend": "cua"}


__all__ = [
    "CuaDriver",
    "DEFAULT_ARGS",
    "DRIVER_VERSION",
    "REQUIRED_TOOLS",
    "discover_cua_driver",
    "normalize_element",
    "process_identity",
]
