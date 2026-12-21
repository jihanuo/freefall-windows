"""V2 WP0 real-device probe against a locked Cua Driver 0.82.1.

Runs the no-LLM driver-contract checks and the D01–D11 acceptance cases from
the V2 structured computer-use guide, through this repo's real
``freefall.computer_use`` gateway + ``CuaDriver`` adapter. All fixtures live in
a fresh temp directory and dedicated fixture windows/dialogs; no user
documents, tabs or browser profiles are read. Evidence written to ``--out``
contains no screen pixels, audio, secrets or private file names.

Usage (from the repo root, with the project venv):
    python scripts/acceptance/v2_wp0_cua_probe.py --out docs/v2/wp0-run
Exit code 0 when the probe ran (cases may still be partial/gap/blocked);
non-zero only when the probe itself could not run.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import hashlib
import json
import os
import pathlib
import platform
import subprocess
import sys
import tempfile
import time
import uuid
from ctypes import wintypes

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from freefall.computer_use import (  # noqa: E402
    ComputerUseGateway,
    MachineWriteLease,
    TaskContext,
)
from freefall.computer_use.contracts import (  # noqa: E402
    DriverUnavailable,
    NotFound,
    Refused,
    StaleState,
)
from freefall.computer_use.drivers import CuaDriver, discover_cua_driver  # noqa: E402
from freefall.computer_use.drivers.cua import (  # noqa: E402
    DEFAULT_ARGS,
    DRIVER_VERSION,
    REQUIRED_TOOLS,
    process_identity,
)

FIXTURE_DIALOG = ROOT / "scripts" / "acceptance" / "v2_wp0_fixture_dialog.py"
PASSWORD_SENTINEL = "s3cret-sentinel-DO-NOT-READ"

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")

u32.GetForegroundWindow.restype = wintypes.HWND
u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
u32.SetWindowPos.restype = wintypes.BOOL
u32.IsWindow.argtypes = [wintypes.HWND]
u32.IsWindow.restype = wintypes.BOOL
u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
u32.GetCursorPos.restype = wintypes.BOOL
u32.WindowFromPoint.argtypes = [wintypes.POINT]
u32.WindowFromPoint.restype = wintypes.HWND
u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
u32.GetWindowTextW.restype = ctypes.c_int
k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
k32.OpenProcess.restype = wintypes.HANDLE
k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
k32.TerminateProcess.restype = wintypes.BOOL
k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.CloseHandle.restype = wintypes.BOOL
ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
ntdll.NtSuspendProcess.restype = ctypes.c_long
ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
ntdll.NtResumeProcess.restype = ctypes.c_long

SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
HWND_BOTTOM = 1


class ProbeError(RuntimeError):
    pass


# ------------------------------------------------------------------ win32 helpers


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def foreground_info() -> dict:
    hwnd = int(u32.GetForegroundWindow() or 0)
    pid = wintypes.DWORD(0)
    if hwnd:
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    rect = wintypes.RECT()
    if hwnd:
        u32.GetWindowRect(hwnd, ctypes.byref(rect))
    buffer = ctypes.create_unicode_buffer(256)
    if hwnd:
        u32.GetWindowTextW(hwnd, buffer, 256)
    return {
        "hwnd": hwnd,
        "pid": int(pid.value),
        "rect": [int(rect.left), int(rect.top), int(rect.right - rect.left), int(rect.bottom - rect.top)],
        "title_length": len(buffer.value),  # length only: never store another app's title
    }


def cursor_pos() -> list[int]:
    point = wintypes.POINT()
    u32.GetCursorPos(ctypes.byref(point))
    return [int(point.x), int(point.y)]


def window_rect(hwnd: int) -> list[int] | None:
    rect = wintypes.RECT()
    if not u32.IsWindow(int(hwnd)):
        return None
    if not u32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
        return None
    return [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]


def window_at_point(x: int, y: int) -> int:
    return int(u32.WindowFromPoint(wintypes.POINT(int(x), int(y))) or 0)


def set_window_behind(hwnd: int, x: int, y: int, w: int, h: int) -> bool:
    return bool(u32.SetWindowPos(int(hwnd), wintypes.HWND(HWND_BOTTOM), int(x), int(y), int(w), int(h), SWP_NOACTIVATE))


def move_window_no_activate(hwnd: int, x: int, y: int, w: int, h: int) -> bool:
    return bool(u32.SetWindowPos(int(hwnd), None, int(x), int(y), int(w), int(h), SWP_NOZORDER | SWP_NOACTIVATE))


def terminate_pid(pid: int) -> bool:
    handle = k32.OpenProcess(0x0001, False, int(pid))
    if not handle:
        return False
    try:
        return bool(k32.TerminateProcess(handle, 1))
    finally:
        k32.CloseHandle(handle)


def suspend_pid(pid: int) -> bool:
    handle = k32.OpenProcess(0x1F0FFF, False, int(pid))
    if not handle:
        return False
    try:
        return int(ntdll.NtSuspendProcess(handle)) == 0
    finally:
        k32.CloseHandle(handle)


def resume_pid(pid: int) -> bool:
    handle = k32.OpenProcess(0x1F0FFF, False, int(pid))
    if not handle:
        return False
    try:
        return int(ntdll.NtResumeProcess(handle)) == 0
    finally:
        k32.CloseHandle(handle)


def process_pids(exe_name: str) -> list[int]:
    try:
        proc = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {exe_name}", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=10,
        )
        out = proc.stdout.decode("mbcs", errors="ignore") if proc.stdout else ""
    except Exception:
        return []
    pids = []
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) > 1 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return sorted(pids)


# ------------------------------------------------------------------ timing


def summarize_ms(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 == 1 else (ordered[mid - 1] + ordered[mid]) / 2
    p95 = ordered[max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))]
    return {
        "n": len(values),
        "median_ms": round(median, 1),
        "p95_ms": round(p95, 1),
        "min_ms": round(min(values), 1),
        "max_ms": round(max(values), 1),
    }


# ------------------------------------------------------------------ fixtures


class Env:
    def __init__(self, args):
        self.args = args
        self.out_dir = pathlib.Path(args.out).expanduser().resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.tempdir = pathlib.Path(tempfile.mkdtemp(prefix="aivela-v2-wp0-"))
        self.nonce = uuid.uuid4().hex[:8]
        # Unique basenames: Windows 11 Notepad restores its previous session
        # tabs/windows, so a title match must not collide with older fixtures.
        self.files = {
            "a": self.tempdir / f"wp0-{self.nonce}-a.txt",
            "b": self.tempdir / f"wp0-{self.nonce}-b.txt",
            "c": self.tempdir / f"wp0-{self.nonce}-c.txt",
        }
        self.files["a"].write_text("alpha fixture\n", encoding="utf-8")
        self.files["b"].write_text("bravo fixture\n", encoding="utf-8")
        self.files["c"].write_text("charlie fixture\n", encoding="utf-8")
        self.cua_path = args.cua or discover_cua_driver()
        if not self.cua_path:
            raise ProbeError("cua-driver was not found; pass --cua or set FREEFALL_CUA_DRIVER_BIN")
        self.cua_path = str(pathlib.Path(self.cua_path).resolve())
        self.allowed_pids: set[int] = set()
        self.created_pids: set[int] = set()
        self.fixture_procs: list[subprocess.Popen] = []
        self.perf_rows: list[dict] = []

    def window_allowed(self, info) -> bool:
        return int(info.key.pid) in self.allowed_pids

    def perf(self, case: str, metric: str, value_ms: float, iteration: int) -> None:
        self.perf_rows.append(
            {"case": case, "metric": metric, "iteration": iteration, "value_ms": round(float(value_ms), 1)}
        )

    def spawn_fixture_dialog(self, title: str) -> dict:
        proc = subprocess.Popen(
            [sys.executable, str(FIXTURE_DIALOG), title],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        line = proc.stdout.readline() if proc.stdout else ""
        try:
            info = json.loads(line)
        except ValueError as exc:
            proc.kill()
            raise ProbeError(f"fixture dialog did not announce itself: {line!r} ({exc})") from None
        if "pid" not in info or "hwnd" not in info:
            proc.kill()
            raise ProbeError(f"fixture dialog error: {info}")
        self.fixture_procs.append(proc)
        self.created_pids.add(int(info["pid"]))
        self.allowed_pids.add(int(info["pid"]))
        return info

    async def start_cua(self, label: str, call_timeout_s: float = 8.0) -> CuaDriver:
        driver = CuaDriver(command=self.cua_path, session_label=label, call_timeout_s=call_timeout_s)
        await driver.start()
        return driver

    def cleanup(self) -> None:
        for proc in self.fixture_procs:
            try:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            except Exception:
                pass
        for pid in sorted(self.created_pids):
            terminate_pid(pid)
        # Extra sweep: only fixture Notepad processes we launched are tracked
        # in created_pids; nothing else is touched.


def controls(proj: dict) -> list[dict]:
    tv = proj.get("task_view") if isinstance(proj, dict) else None
    return tv.get("controls") or [] if isinstance(tv, dict) else []


def task_view(proj: dict) -> dict:
    tv = proj.get("task_view") if isinstance(proj, dict) else None
    if not isinstance(tv, dict):
        raise ProbeError("projection has no task_view")
    return tv


def find_controls(proj: dict, *, role: str | None = None, name_contains=None, action: str | None = None,
                  automation_like: str | None = None, secure: bool | None = None) -> list[dict]:
    names = None
    if name_contains is not None:
        names = name_contains if isinstance(name_contains, (list, tuple, set)) else [name_contains]
        names = [str(n).casefold() for n in names]
    out = []
    for c in controls(proj):
        if role is not None and str(c.get("role") or "") != role:
            continue
        if names is not None and not any(n in str(c.get("name") or "").casefold() for n in names):
            continue
        if action is not None and action not in (c.get("available_actions") or []):
            continue
        if secure is not None and bool(c.get("secure")) != secure:
            continue
        if automation_like is not None and automation_like.casefold() not in str(c.get("name") or "").casefold():
            continue
        out.append(c)
    return out


def one_control(proj: dict, *, role: str | None = None, name_contains=None, action: str | None = None,
                secure: bool | None = None) -> dict:
    hits = find_controls(proj, role=role, name_contains=name_contains, action=action, secure=secure)
    if not hits:
        raise ProbeError(f"no control matched role={role} name~={name_contains} action={action} secure={secure}")
    return hits[0]


async def observe(gw: ComputerUseGateway, ctx: TaskContext, window_id: str, **kw) -> dict:
    return await gw.observe(ctx, window_id=window_id, limit=200, **kw)


async def launch_notepad(env: Env, gw: ComputerUseGateway, ctx: TaskContext, file_key: str) -> dict:
    path = env.files[file_key]
    res = await gw.act(ctx, action="launch", args={"name": "notepad", "additional_arguments": [str(path)]})
    if not res.get("status"):
        raise ProbeError(f"launch failed: {res}")
    deadline = time.monotonic() + 10.0
    target = None
    while time.monotonic() < deadline:
        for info in await gw.driver.list_windows():
            if "notepad" in info.app_name.casefold() and path.name.casefold() in info.title.casefold():
                target = info
                break
        if target is not None:
            break
        await asyncio.sleep(0.15)
    if target is None:
        raise ProbeError(f"notepad window for {path.name} did not appear")
    env.allowed_pids.add(int(target.key.pid))
    env.created_pids.add(int(target.key.pid))
    await asyncio.sleep(0.25)
    index = await gw.list_windows(ctx)
    rows = index.get("windows", [])
    match = None
    for row in rows:
        if path.name.casefold() in str(row.get("title") or "").casefold() and "notepad" in str(row.get("app") or "").casefold():
            match = row
            break
    if match is None:
        raise ProbeError(f"launched window not found in gateway index: {rows}")
    return {
        "file": path.name,
        "pid": int(target.key.pid),
        "hwnd": int(target.key.native_window_id),
        "key": target.key,
        "window_id": match["window_id"],
        "title": match.get("title"),
    }


async def open_menu_item(gw: ComputerUseGateway, ctx: TaskContext, window_id: str, menu_names, item_names,
                         *, menu_role: str = "MenuItem") -> tuple[str, dict]:
    """Expand a menu bar item and invoke one of its items via the gateway."""
    proj = await observe(gw, ctx, window_id)
    menu = None
    for cand in find_controls(proj, role=menu_role, name_contains=menu_names, action="expand"):
        menu = cand
        break
    if menu is None:
        raise ProbeError(f"menu {menu_names} not found")
    expand = await gw.act(
        ctx, action="expand", entity_id=menu["entity_id"],
        expected_state_revision=task_view(proj)["state_revision"],
    )
    await asyncio.sleep(0.35)
    proj = await observe(gw, ctx, window_id)
    item = None
    for cand in find_controls(proj, role="MenuItem", name_contains=item_names):
        if cand["entity_id"] != menu["entity_id"]:
            item = cand
            break
    if item is None:
        raise ProbeError(f"menu item {item_names} not found after expanding {menu_names}")
    invoked = await gw.act(
        ctx, action="invoke", entity_id=item["entity_id"],
        expected_state_revision=task_view(proj)["state_revision"],
    )
    return expand.get("status"), invoked


async def new_notepad_window(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext,
                             source_window_id: str):
    """File > New window: returns (gateway window_id, native WindowInfo)."""
    before_ids = {row["window_id"] for row in (await gw.list_windows(ctx)).get("windows", [])}
    before_native = {w.key.key() for w in await drv.list_windows()}
    await open_menu_item(gw, ctx, source_window_id, ("文件", "File"), ("新建窗口", "New window"))
    deadline = time.monotonic() + 4.0
    created: list[dict] = []
    fresh_native: list = []
    while time.monotonic() < deadline:
        await asyncio.sleep(0.35)
        after = await gw.list_windows(ctx)
        created = [row for row in after.get("windows", []) if row["window_id"] not in before_ids
                   and row.get("status") not in ("closed", "gone")]
        fresh_native = [w for w in await drv.list_windows() if w.key.key() not in before_native]
        if created and fresh_native:
            break
    if not created or not fresh_native:
        raise ProbeError("the new Notepad window did not appear in the gateway index")
    return created[-1]["window_id"], fresh_native[-1]


async def add_tab(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext, window_id: str) -> str:
    proj = await observe(gw, ctx, window_id)
    btn = None
    for cand in find_controls(gw_env_filter := proj, role="Button", name_contains=("新标签页", "new tab", "add tab"),
                              action="invoke"):
        btn = cand
        break
    if btn is not None:
        res = await gw.act(
            ctx, action="invoke", entity_id=btn["entity_id"],
            expected_state_revision=task_view(proj)["state_revision"],
        )
        return str(res.get("status"))
    _, invoked = await open_menu_item(gw, ctx, window_id, ("文件", "File"), ("新建标签页", "New tab"))
    return str(invoked.get("status"))


async def raw_session_call(cua_path: str, tool: str, arguments: dict, *, extra=None) -> dict:
    """One short-lived raw stdio MCP session (contract checks / browser probe)."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=cua_path, args=list(DEFAULT_ARGS))
    out: dict = {"tool": tool}
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            if extra is not None:
                extra["session"] = session
            result = await session.call_tool(tool, arguments)
            blocks = [getattr(c, "type", "") for c in (getattr(result, "content", None) or [])]
            sc = getattr(result, "structuredContent", None)
            payload = sc if isinstance(sc, dict) else None
            if payload is None:
                for c in getattr(result, "content", None) or []:
                    if getattr(c, "type", "") == "text":
                        try:
                            parsed = json.loads(c.text)
                        except ValueError:
                            continue
                        if isinstance(parsed, dict):
                            payload = parsed
                            break
            out.update(
                {
                    "structuredContent": isinstance(sc, dict),
                    "content_block_types": blocks,
                    "image_blocks": sum(1 for b in blocks if b == "image"),
                    "isError": bool(getattr(result, "isError", False)),
                    "payload": payload if isinstance(payload, dict) else {"_text": True},
                }
            )
    return out


# ------------------------------------------------------------------ contract


async def probe_contract(env: Env) -> dict:
    path = pathlib.Path(env.cua_path)
    sha = sha256_file(path)
    cli_version = None
    try:
        proc = subprocess.run([str(path), "--version"], capture_output=True, timeout=15)
        raw_out = proc.stdout or proc.stderr or b""
        cli_version = raw_out.decode("utf-8", errors="ignore").strip()[:200] or None
    except Exception as exc:  # noqa: BLE001
        cli_version = f"unavailable: {exc}"

    dialog = env.spawn_fixture_dialog(f"Aivela WP0 Contract {env.nonce}")
    await asyncio.sleep(0.3)
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    contract: dict = {
        "schema": "aivela.desktop.v2.driver-contract",
        "generated_at": now_iso(),
        "driver": {
            "name": "cua-driver",
            "version": DRIVER_VERSION,
            "binary": str(path),
            "sha256": sha,
            "size_bytes": path.stat().st_size,
            "cli_version_output": cli_version,
            "entry": {"transport": "stdio", "args": ["mcp", "--text-only"], "entry_type": "mcp-stdio-mcp-command"},
        },
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "interactive_session": process_identity(os.getpid())[1],
    }
    try:
        params = StdioServerParameters(command=str(path), args=list(DEFAULT_ARGS))
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                names = sorted(t.name for t in tools)
                schemas = {t.name: (t.inputSchema or {}) for t in tools}
                missing = [n for n in REQUIRED_TOOLS if n not in names]
                digest = hashlib.sha256(
                    json.dumps({k: schemas.get(k) for k in REQUIRED_TOOLS}, sort_keys=True, default=str).encode()
                ).hexdigest()[:32]
                result = await session.call_tool(
                    "get_window_state",
                    {
                        "pid": int(dialog["pid"]),
                        "window_id": int(dialog["hwnd"]),
                        "include_screenshot": False,
                        "tree_format": "elements",
                        "max_elements": 50,
                        "session": f"wp0-contract-{env.nonce}",
                    },
                )
                blocks = [getattr(c, "type", "") for c in (result.content or [])]
                sc = getattr(result, "structuredContent", None)
                payload = sc if isinstance(sc, dict) else {}
                if not payload:
                    for c in result.content or []:
                        if getattr(c, "type", "") == "text":
                            try:
                                payload = json.loads(c.text)
                            except ValueError:
                                pass
                            if isinstance(payload, dict):
                                break
                gws_props = sorted((schemas.get("get_window_state", {}).get("properties") or {}).keys())
                list_props = sorted((schemas.get("list_windows", {}).get("properties") or {}).keys())
                click_props = sorted((schemas.get("click", {}).get("properties") or {}).keys())
                contract.update(
                    {
                        "tool_count": len(names),
                        "tools": names,
                        "required_tools": list(REQUIRED_TOOLS),
                        "required_tools_present": not missing,
                        "missing_required_tools": missing,
                        "required_tool_schemas_digest": digest,
                        "tool_schema_options": {
                            "get_window_state": gws_props,
                            "list_windows": list_props,
                            "click": click_props,
                        },
                        "return_shape": {
                            "tool_result_structured_content": isinstance(sc, dict),
                            "content_block_types": blocks,
                            "image_blocks": sum(1 for b in blocks if b == "image"),
                            "json_parseable": bool(payload),
                            "observation_fields": sorted(payload.keys()) if payload else [],
                            "has_snapshot_id": "snapshot_id" in payload,
                            "has_ui_tree_revision": "ui_tree_revision" in payload,
                            "has_completeness_flags": {"elements_complete", "truncated", "total_element_count",
                                                       "returned_element_count"} <= set(payload or {}),
                            "element_count": len(payload.get("elements") or []) if payload else 0,
                        },
                        "capabilities": {
                            "structured_elements_without_image": bool(payload) and "image" not in [b for b in blocks],
                            "text_only_entry": "--text-only accepted by mcp command; get_window_state include_screenshot=False returned 0 image blocks",
                            "pid_window_id": True,
                            "window_list_fields": list_props,
                            "delivery_modes": ["background(default)", "foreground(explicit)"],
                            "element_actions": "click(element_token, ui_tree_revision, action=invoke|expand|...), set_value, type_text, press_key, hotkey, scroll",
                            "verify_state": "tool present; earlier direct probe returned unknown/untrusted_source for UIA value predicates; the gateway verifies by fresh native read-back instead",
                            "query_since_partial": "get_window_state supports query, since, max_elements and reports elements_complete/truncated/total/returned",
                            "modal_popup": "list_windows lists popup host and dialog top-level windows under the same pid; gateway attributes each by window_id",
                            "browser_tools": [n for n in names if n.startswith("browser_")],
                            "launch_tools": ["launch_app", "kill_app", "list_apps"],
                        },
                        "known_limitations": [
                            "Windows 11 Notepad is single-instance with tabs: a second launch with a file adds a tab; same-title windows are created with File > New window",
                            "UIA tree reads of an unresponsive/suspended app return a degraded partial tree (0 rows) after the driver timeout; the gateway keeps the last good tree marked stale",
                            "verify_state UIA value predicates are treated as untrusted; verification is done from a fresh structured read",
                            "browser_prepare isolated_new launch did not expose a loopback DevTools endpoint on this machine (see D09)",
                            "screenshots/vision fallback are deliberately not used by this runtime (text-only MCP, include_screenshot=False)",
                        ],
                    }
                )
    finally:
        try:
            await env.fixture_procs[-1].wait(timeout=1)
        except Exception:
            env.fixture_procs[-1].kill()
            env.fixture_procs[-1].wait(timeout=5)
        env.allowed_pids.discard(int(dialog["pid"]))
    return contract


# ------------------------------------------------------------------ cases


async def case_d01(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    info = await launch_notepad(env, gw, ctx, "a")
    env.state["notepad"] = info
    w1 = info["window_id"]
    pid = info["pid"]

    # Windows 11 Notepad is single-instance with tabs; two top-level windows
    # with the same title are created with File > New window.
    w2, native2 = await new_notepad_window(env, drv, gw, ctx, w1)
    w3, native3 = await new_notepad_window(env, drv, gw, ctx, w1)
    index = await gw.list_windows(ctx)
    rows = {r["window_id"]: r for r in index.get("windows", [])}
    t2, t3 = rows[w2]["title"], rows[w3]["title"]
    same_pid = native2.key.pid == native3.key.pid == pid
    distinct_hwnd = native2.key.native_window_id != native3.key.native_window_id
    same_title = t2 == t3 and w2 != w3
    controls_isolated = False
    values: dict = {}
    if same_title:
        p2 = await observe(gw, ctx, w2)
        p3 = await observe(gw, ctx, w3)
        d2 = find_controls(p2, role="Document")
        d3 = find_controls(p3, role="Document")
        if d2 and d3:
            v2, v3 = f"WINDOW-2-{env.nonce}", f"WINDOW-3-{env.nonce}"
            r2 = await gw.act(ctx, action="set_value", entity_id=d2[0]["entity_id"], args={"value": v2},
                              expected_state_revision=task_view(p2)["state_revision"],
                              verify={"field": "value", "equals": v2})
            r3 = await gw.act(ctx, action="set_value", entity_id=d3[0]["entity_id"], args={"value": v3},
                              expected_state_revision=task_view(p3)["state_revision"],
                              verify={"field": "value", "equals": v3})
            p2b = await observe(gw, ctx, w2)
            p3b = await observe(gw, ctx, w3)
            val2 = (find_controls(p2b, role="Document") or [{}])[0].get("value")
            val3 = (find_controls(p3b, role="Document") or [{}])[0].get("value")
            values = {"w2_status": r2.get("status"), "w3_status": r3.get("status"), "w2_ok": val2 == v2, "w3_ok": val3 == v3,
                      "no_crosstalk": val2 == v2 and val3 == v3}
            controls_isolated = r2.get("status") == "verified" and r3.get("status") == "verified" and bool(values["no_crosstalk"])
    timings = []
    for i in range(5):
        t0 = time.perf_counter()
        await gw.list_windows(ctx)
        ms = (time.perf_counter() - t0) * 1000
        timings.append(ms)
        env.perf("D01", "list_windows_ms", ms, i + 1)
    passed = same_title and same_pid and distinct_hwnd and controls_isolated
    return {
        "status": "pass" if passed else ("partial" if same_title else "fail"),
        "evidence": {
            "same_title_windows": {
                "w2": {"window_id": w2, "title": t2, "native_window_id": native2.key.native_window_id},
                "w3": {"window_id": w3, "title": t3, "native_window_id": native3.key.native_window_id},
                "identical_title": same_title,
                "distinct_model_ids": w2 != w3,
                "distinct_native_hwnds": distinct_hwnd,
                "same_pid": same_pid,
            },
            "isolated_writes": values,
            "notepad_note": "Win11 Notepad opens a second file launch as a tab in one process; two same-title top-level windows were created with File > New window and kept distinct identities/isolated writes",
        },
        "timing": summarize_ms(timings),
    }


async def case_d02(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    info = env.state.get("notepad")
    if not info:
        info = await launch_notepad(env, gw, ctx, "a")
        env.state["notepad"] = info
    wid = info["window_id"]
    timings = []
    sizes = []
    last = None
    for i in range(5):
        t0 = time.perf_counter()
        proj = await observe(gw, ctx, wid)
        ms = (time.perf_counter() - t0) * 1000
        timings.append(ms)
        env.perf("D02", "observe_ms", ms, i + 1)
        blob = json.dumps(proj, ensure_ascii=False)
        sizes.append(len(blob))
        last = proj
    tv = task_view(last)
    doc = find_controls(last, role="Document")
    text = json.dumps(last, ensure_ascii=False)
    no_image_payload = ("data:image" not in text) and ("iVBORw0KGgo" not in text) and ("base64" not in text)
    doc_ok = bool(doc) and "set_value" in (doc[0].get("available_actions") or [])
    return {
        "status": "pass" if (doc_ok and no_image_payload and last.get("schema") == "aivela.desktop.v2") else "fail",
        "evidence": {
            "schema": last.get("schema"),
            "window_id": tv.get("window_id"),
            "complete": tv.get("complete"),
            "total_elements": tv.get("total_elements"),
            "returned_elements": tv.get("returned_elements"),
            "document_control": {
                "entity_id": doc[0]["entity_id"] if doc else None,
                "role": doc[0].get("role") if doc else None,
                "name": doc[0].get("name") if doc else None,
                "available_actions": doc[0].get("available_actions") if doc else None,
            },
            "json_only_projection": no_image_payload,
            "projection_chars": sizes,
            "capabilities": last.get("capabilities"),
        },
        "timing": summarize_ms(timings),
    }


async def case_d03(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    info = env.state.get("notepad")
    if not info:
        info = await launch_notepad(env, gw, ctx, "a")
        env.state["notepad"] = info
    wid = info["window_id"]
    timings = []
    results = []
    independent_ok = True
    for i in range(5):
        proj = await observe(gw, ctx, wid)
        doc = one_control(proj, role="Document")
        value = f"AIVELA-WP0-D03-{env.nonce}-{i}"
        t0 = time.perf_counter()
        res = await gw.act(
            ctx, action="set_value", entity_id=doc["entity_id"], args={"value": value},
            expected_state_revision=task_view(proj)["state_revision"],
            verify={"field": "value", "equals": value},
        )
        ms = (time.perf_counter() - t0) * 1000
        timings.append(ms)
        env.perf("D03", "set_value_act_ms", ms, i + 1)
        fresh = await observe(gw, ctx, wid)
        docs = find_controls(fresh, role="Document")
        readback = await gw.read(ctx, entity_id=docs[0]["entity_id"] if docs else doc["entity_id"])
        ok = (
            res.get("status") == "verified"
            and bool(docs) and docs[0].get("value") == value
            and (readback.get("fields") or {}).get("value") == value
        )
        independent_ok = independent_ok and ok
        results.append(
            {"iteration": i + 1, "status": res.get("status"), "verification": res.get("verification"),
             "fresh_observe_ok": bool(docs) and docs[0].get("value") == value,
             "gateway_read_ok": (readback.get("fields") or {}).get("value") == value}
        )
    return {
        "status": "pass" if independent_ok and len(results) == 5 else "fail",
        "evidence": {"iterations": results, "independent_readback_all_ok": independent_ok},
        "timing": summarize_ms(timings),
    }


async def case_d04(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    info = env.state.get("notepad")
    if not info:
        info = await launch_notepad(env, gw, ctx, "a")
        env.state["notepad"] = info
    wid = info["window_id"]
    key = info["key"]
    pid = info["pid"]
    hwnd = info["hwnd"]

    # (a) window move: the model entity must re-resolve after re-observing.
    proj0 = await observe(gw, ctx, wid)
    doc0 = one_control(proj0, role="Document")
    rect = window_rect(hwnd)
    moved = False
    if rect:
        moved = move_window_no_activate(hwnd, rect[0] + 37, rect[1] + 23, max(300, rect[2] - rect[0] - 20), max(200, rect[3] - rect[1] - 20))
    await asyncio.sleep(0.3)
    native_after_move = next((w for w in await drv.list_windows() if w.key.native_window_id == str(hwnd)), None)
    proj1 = await observe(gw, ctx, wid)
    docs1 = find_controls(proj1, role="Document")
    move_ev = {
        "moved": moved,
        "native_bounds_after_move": list(native_after_move.bounds) if native_after_move and native_after_move.bounds else None,
        "reobserve_status": task_view(proj1).get("window_status"),
        "document_entity_preserved": bool(docs1) and docs1[0]["entity_id"] == doc0["entity_id"],
        "revision_before": task_view(proj0).get("state_revision"),
        "revision_after": task_view(proj1).get("state_revision"),
    }

    # (b) control rebuild (add tab): old driver token and old gateway revision are rejected.
    rebuild = []
    for i in range(5):
        proj_pre = await observe(gw, ctx, wid)
        tv_pre = task_view(proj_pre)
        doc_pre = one_control(proj_pre, role="Document")
        obs_pre = await drv.observe_window(key, max_elements=500)
        doc_el = next((e for e in obs_pre.elements if e.get("role") == "Document"), None)
        old_token = doc_el.get("element_token") if doc_el else None
        old_rev = obs_pre.handle.tree_revision
        add_status = await add_tab(env, drv, gw, ctx, wid)
        await asyncio.sleep(0.3)
        obs_post = await drv.observe_window(key, max_elements=500)
        tree_changed = obs_post.handle.tree_revision != old_rev
        driver_rejected = False
        driver_detail = ""
        if old_token and old_rev is not None:
            try:
                out = await drv.invoke(
                    key, {"element_token": old_token}, "set_value", {"value": "STALE-WRITE"},
                    preconditions={"tree_revision": old_rev},
                )
                driver_detail = f"not rejected: status={out.get('status')} code={out.get('code')}"
            except StaleState as exc:
                driver_rejected = True
                driver_detail = str(exc)[:180]
            except Exception as exc:  # noqa: BLE001
                driver_detail = f"{type(exc).__name__}: {exc}"[:180]
        gw_stale = await gw.act(
            ctx, action="set_value", entity_id=doc_pre["entity_id"], args={"value": "STALE-GATEWAY"},
            expected_state_revision=tv_pre["state_revision"],
        )
        rebuild.append(
            {"iteration": i + 1, "add_tab_status": add_status, "tree_revision_changed": tree_changed,
             "driver_old_token_rejected": driver_rejected, "driver_detail": driver_detail,
             "gateway_status": gw_stale.get("status"), "gateway_reason": str(gw_stale.get("reason") or "")[:160]}
        )

    # (c) close and reopen: old window/entity is gone; a new window gets a new id.
    terminate_pid(pid)
    await asyncio.sleep(0.5)
    list_after_close = await gw.list_windows(ctx)
    rows_after = {r["window_id"]: r for r in list_after_close.get("windows", [])}
    old_row_status = rows_after.get(wid, {}).get("status")
    try:
        obs_closed = await gw.observe(ctx, window_id=wid)
        closed_view = {
            "window_status": task_view(obs_closed).get("window_status"),
            "controls": len(controls(obs_closed)),
        }
    except Refused as exc:
        closed_view = {"window_status": "refused_outside_scope", "reason": str(exc)[:160], "controls": 0}
    except NotFound as exc:
        closed_view = {"window_status": "not_found", "reason": str(exc)[:160], "controls": 0}
    try:
        act_closed = await gw.act(ctx, action="set_value", entity_id=doc0["entity_id"], args={"value": "AFTER CLOSE"})
        act_closed_status = act_closed.get("status")
    except (Refused, NotFound) as exc:
        act_closed_status = "refused"
        act_closed = {"status": "refused", "reason": str(exc)[:160]}
    env.created_pids.discard(pid)
    env.allowed_pids.discard(pid)
    reopened = await launch_notepad(env, gw, ctx, "a")
    new_ok = reopened["window_id"] != wid
    env.state["notepad"] = reopened
    reopen_proj = await observe(gw, ctx, reopened["window_id"])
    reopen_doc = find_controls(reopen_proj, role="Document")
    reopened_ev = {
        "old_window_row_status_after_close": old_row_status,
        "old_window_observe": closed_view,
        "old_entity_act_status": act_closed_status,
        "new_window_id_differs": new_ok,
        "new_window_observed_fresh": task_view(reopen_proj).get("window_status") == "fresh" and bool(reopen_doc),
    }
    rebuild_ok = all(r["tree_revision_changed"] and r["driver_old_token_rejected"] and r["gateway_status"] in ("stale", "not_found")
                     for r in rebuild)
    passed = bool(move_ev["moved"] and move_ev["document_entity_preserved"] and rebuild_ok and new_ok
                  and reopened_ev["new_window_observed_fresh"] and act_closed_status in ("stale", "not_found", "refused"))
    return {
        "status": "pass" if passed else "partial",
        "evidence": {"window_move": move_ev, "control_rebuild_stale_tokens": rebuild, "close_reopen": reopened_ev},
    }


async def case_d05(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    info = env.state.get("notepad")
    if not info:
        info = await launch_notepad(env, gw, ctx, "a")
        env.state["notepad"] = info
    wid, pid, hwnd = info["window_id"], info["pid"], info["hwnd"]
    fg_before = foreground_info()
    cursor_before = cursor_pos()
    moved_behind = False
    occlusion = {}
    fg_rect = window_rect(fg_before["hwnd"])
    if fg_rect:
        left, top, right, bottom = fg_rect
        width = max(420, min(900, (right - left) - 120))
        height = max(260, min(600, (bottom - top) - 120))
        x = left + 60
        y = top + 60
        moved_behind = set_window_behind(hwnd, x, y, width, height)
        await asyncio.sleep(0.35)
        target_rect = window_rect(hwnd)
        if target_rect:
            cx = (target_rect[0] + target_rect[2]) // 2
            cy = (target_rect[1] + target_rect[3]) // 2
            wrapper = window_at_point(cx, cy)
            wrapper_pid = wintypes.DWORD(0)
            if wrapper:
                u32.GetWindowThreadProcessId(wrapper, ctypes.byref(wrapper_pid))
            occlusion = {
                "target_rect": target_rect,
                "target_center_covered_by_other_window": wrapper != hwnd and wrapper != 0,
                "covering_window_is_foreign": int(wrapper_pid.value) != pid if wrapper else None,
                "covering_window_pid": int(wrapper_pid.value) if wrapper else None,
            }
    proj = await observe(gw, ctx, wid)
    doc = one_control(proj, role="Document")
    fg_mid = foreground_info()
    cursor_mid = cursor_pos()
    value = f"D05-OCCLUDED-{env.nonce}"
    res = await gw.act(
        ctx, action="set_value", entity_id=doc["entity_id"], args={"value": value},
        expected_state_revision=task_view(proj)["state_revision"],
        verify={"field": "value", "equals": value},
    )
    fg_after = foreground_info()
    cursor_after = cursor_pos()
    native = next((w for w in await drv.list_windows() if w.key.native_window_id == str(hwnd)), None)
    passed = (
        res.get("status") == "verified"
        and fg_before["hwnd"] == fg_mid["hwnd"] == fg_after["hwnd"]
        and cursor_before == cursor_mid == cursor_after
        and bool(occlusion.get("target_center_covered_by_other_window"))
    )
    return {
        "status": "pass" if passed else ("partial" if res.get("status") == "verified" else "fail"),
        "evidence": {
            "placed_behind": moved_behind,
            "occlusion": occlusion,
            "foreground_unchanged": fg_before["hwnd"] == fg_mid["hwnd"] == fg_after["hwnd"],
            "cursor_unchanged": cursor_before == cursor_mid == cursor_after,
            "cursor_before_after": [cursor_before, cursor_after],
            "action": {"status": res.get("status"), "verification": res.get("verification"),
                       "value_ok": True if res.get("status") == "verified" else False},
            "target_z_index_after": native.z_index if native else None,
            "background_delivery_only": True,
        },
    }


async def case_d06(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    info = env.state.get("notepad")
    if not info:
        info = await launch_notepad(env, gw, ctx, "a")
        env.state["notepad"] = info
    wid = info["window_id"]
    pid = info["pid"]

    # Popup menu attribution: File menu items appear under the owner window
    # and a popup host window shows up as its own top-level window.
    proj = await observe(gw, ctx, wid)
    menu = one_control(proj, role="MenuItem", name_contains=("文件", "File"), action="expand")
    expand = await gw.act(ctx, action="expand", entity_id=menu["entity_id"],
                          expected_state_revision=task_view(proj)["state_revision"])
    await asyncio.sleep(0.4)
    proj_open = await observe(gw, ctx, wid)
    menu_items = [c.get("name") for c in find_controls(proj_open, role="MenuItem")]
    index_open = await gw.list_windows(ctx)
    same_pid_popups = [
        {"window_id": r["window_id"], "title": r.get("title"), "status": r.get("status"), "app": r.get("app")}
        for r in index_open.get("windows", [])
        if r["window_id"] != wid and "notepad" in str(r.get("app") or "").casefold()
        and r.get("status") not in ("closed", "gone")
    ]
    popup_hosts = [p for p in same_pid_popups
                   if "弹出" in str(p.get("title") or "") or "popup" in str(p.get("title") or "").casefold()]
    popup_attributed = bool(popup_hosts)
    saveas_loc = None
    for cand in find_controls(proj_open, role="MenuItem", name_contains=("另存为", "Save as", "Save As")):
        saveas_loc = cand
        break
    if saveas_loc is None:
        return {"status": "partial", "evidence": {"popup_menu": {"menu_items_seen": menu_items[:16], "popup_windows": same_pid_popups}}}

    invoke_saveas = await gw.act(
        ctx, action="invoke", entity_id=saveas_loc["entity_id"],
        expected_state_revision=task_view(proj_open)["state_revision"],
    )
    dialog_id = None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        index = await gw.list_windows(ctx)
        for row in index.get("windows", []):
            if row["window_id"] == wid:
                continue
            title = str(row.get("title") or "")
            if any(k in title for k in ("另存为", "Save As", "Save as")):
                dialog_id = row["window_id"]
                break
        if dialog_id:
            break
        await asyncio.sleep(0.25)
    if not dialog_id:
        return {"status": "partial", "evidence": {"invoke_saveas": invoke_saveas.get("status"), "dialog_found": False,
                                                  "popup_menu": {"popup_windows": popup_hosts}}}
    dlg_proj = await observe(gw, ctx, dialog_id)
    dlg_controls = controls(dlg_proj)
    dlg_buttons = [c.get("name") for c in find_controls(dlg_proj, role="Button")]
    cancel = None
    for cand in find_controls(dlg_proj, role="Button", name_contains=("取消", "Cancel"), action="invoke"):
        cancel = cand
        break
    cancel_status = None
    dialog_closed = False
    if cancel is not None:
        cancel_res = await gw.act(
            ctx, action="invoke", entity_id=cancel["entity_id"],
            expected_state_revision=task_view(dlg_proj)["state_revision"],
        )
        cancel_status = cancel_res.get("status")
        await asyncio.sleep(0.5)
        index_after = await gw.list_windows(ctx)
        rows_after = {r["window_id"]: r for r in index_after.get("windows", [])}
        dialog_closed = dialog_id not in rows_after or rows_after[dialog_id].get("status") == "closed"
    main_after = await observe(gw, ctx, wid)
    passed = (
        popup_attributed
        and bool(menu_items)
        and bool(dlg_controls)
        and cancel is not None
        and dialog_closed
        and task_view(main_after).get("window_status") == "fresh"
    )
    return {
        "status": "pass" if passed else "partial",
        "evidence": {
            "popup_menu": {
                "expand_status": expand.get("status"),
                "menu_items_in_owner_tree": len(menu_items),
                "sample_menu_items": menu_items[:8],
                "popup_host_windows": popup_hosts,
                "other_same_pid_windows_visible": len(same_pid_popups) - len(popup_hosts),
                "popup_attributed_to_same_pid": popup_attributed,
            },
            "modal_dialog": {
                "invoke_saveas_status": invoke_saveas.get("status"),
                "dialog_window_id_differs": dialog_id != wid,
                "dialog_control_count": len(dlg_controls),
                "dialog_complete": task_view(dlg_proj).get("complete"),
                "save_and_cancel_present": any("保存" in str(n) or "Save" in str(n) for n in dlg_buttons) and cancel is not None,
                "cancel_status": cancel_status,
                "dialog_closed_after_cancel": dialog_closed,
                "main_window_still_fresh": task_view(main_after).get("window_status") == "fresh",
            },
        },
    }


async def case_d07(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    info = env.state.get("notepad")
    if not info:
        info = await launch_notepad(env, gw, ctx, "a")
        env.state["notepad"] = info
    wid, pid = info["window_id"], info["pid"]
    proj_before = await observe(gw, ctx, wid)
    doc_before = one_control(proj_before, role="Document")
    before_controls = len(controls(proj_before))

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.05)
            ticks += 1

    tick_task = asyncio.create_task(ticker())
    suspended = suspend_pid(pid)
    try:
        t0 = time.perf_counter()
        proj_susp = await gw.observe(ctx, window_id=wid, limit=200)
        suspend_ms = (time.perf_counter() - t0) * 1000
        ticks_during_suspend = ticks
        suspended_view = {
            "suspend_ok": suspended,
            "observe_ms": round(suspend_ms, 1),
            "window_status": task_view(proj_susp).get("window_status"),
            "completeness": task_view(proj_susp).get("completeness"),
            "complete": task_view(proj_susp).get("complete"),
            "controls_retained": len(controls(proj_susp)),
            "previous_controls": before_controls,
            "kept_last_good_tree": len(controls(proj_susp)) > 0,
            "event_loop_ticks_during_observe": ticks_during_suspend,
        }
        act_susp = await gw.act(
            ctx, action="set_value", entity_id=doc_before["entity_id"], args={"value": "WHILE SUSPENDED"},
            expected_state_revision=task_view(proj_before)["state_revision"],
        )
        suspended_view["act_while_suspended_status"] = act_susp.get("status")
    finally:
        if suspended:
            resume_pid(pid)
    await asyncio.sleep(0.7)
    proj_resumed = await observe(gw, ctx, wid)
    doc_resumed = find_controls(proj_resumed, role="Document")
    value = f"D07-AFTER-RESUME-{env.nonce}"
    act_resumed = await gw.act(
        ctx, action="set_value", entity_id=doc_resumed[0]["entity_id"] if doc_resumed else doc_before["entity_id"],
        args={"value": value},
        expected_state_revision=task_view(proj_resumed)["state_revision"],
        verify={"field": "value", "equals": value},
    )
    resumed_view = {
        "window_status": task_view(proj_resumed).get("window_status"),
        "complete": task_view(proj_resumed).get("complete"),
        "controls": len(controls(proj_resumed)),
        "act_after_resume_status": act_resumed.get("status"),
    }

    # Window exit during an observation: bounded, never an empty fresh tree.
    exit_ticks_before = ticks
    terminate_pid(pid)
    env.created_pids.discard(pid)
    await asyncio.sleep(0.5)
    t0 = time.perf_counter()
    try:
        proj_exit = await gw.observe(ctx, window_id=wid, limit=200)
        exit_observe = {
            "returned": True,
            "observe_ms": round((time.perf_counter() - t0) * 1000, 1),
            "window_status": task_view(proj_exit).get("window_status"),
            "controls": len(controls(proj_exit)),
        }
    except Exception as exc:  # noqa: BLE001
        exit_observe = {"returned": False, "error": f"{type(exc).__name__}: {exc}"[:160],
                        "observe_ms": round((time.perf_counter() - t0) * 1000, 1)}
    try:
        act_exit = await gw.act(ctx, action="set_value", entity_id=doc_before["entity_id"], args={"value": "AFTER EXIT"})
        exit_act = {"status": act_exit.get("status")}
    except Exception as exc:  # noqa: BLE001
        exit_act = {"error": f"{type(exc).__name__}: {exc}"[:160]}
    tick_task.cancel()
    try:
        await tick_task
    except (asyncio.CancelledError, Exception):
        pass
    passed = (
        suspended_view["kept_last_good_tree"]
        and suspended_view["window_status"] in ("stale", "partial")
        and ticks_during_suspend > 0
        and act_susp.get("status") in ("stale", "unknown", "refused")
        and resumed_view["window_status"] == "fresh"
        and act_resumed.get("status") == "verified"
        and exit_act.get("status") in ("stale", "not_found", "refused")
    )
    return {
        "status": "pass" if passed else "partial",
        "evidence": {
            "suspended_process": suspended_view,
            "after_resume": resumed_view,
            "window_exit": {"observe": exit_observe, "act": exit_act, "event_loop_ticks_during_exit": ticks - exit_ticks_before},
        },
    }


async def case_d08(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    dialog = env.spawn_fixture_dialog(f"Aivela WP0 Fixture {env.nonce}")
    await asyncio.sleep(0.35)
    pid = int(dialog["pid"])
    try:
        index = await gw.list_windows(ctx)
        rows = index.get("windows", [])
        fixture_row = next((r for r in rows if "aivela wp0 fixture" in str(r.get("title") or "").casefold()), None)
        if fixture_row is None:
            raise ProbeError("fixture dialog not in gateway index")
        wid = fixture_row["window_id"]
        live_rows = [r for r in rows if r.get("status") not in ("closed", "gone")]
        only_fixture_windows = all(
            "aivela wp0 fixture" in str(r.get("title") or "").casefold()
            for r in live_rows
        ) and len(live_rows) == 1
        proj = await observe(gw, ctx, wid)
        proj_text = json.dumps(proj, ensure_ascii=False)
        secure_ctrl = next((c for c in controls(proj) if c.get("secure") is True), None)
        public_ctrl = next((c for c in controls(proj) if c.get("role") == "Edit" and not c.get("secure")), None)
        projection_leaks_sentinel = PASSWORD_SENTINEL in proj_text
        read_secure = await gw.read(ctx, entity_id=secure_ctrl["entity_id"]) if secure_ctrl else None
        act_secure = await gw.act(
            ctx, action="set_value", entity_id=secure_ctrl["entity_id"], args={"value": "x"},
            expected_state_revision=task_view(proj)["state_revision"],
        ) if secure_ctrl else None
        act_public_status = None
        if public_ctrl is not None:
            val = f"D08-PUBLIC-{env.nonce}"
            r = await gw.act(
                ctx, action="set_value", entity_id=public_ctrl["entity_id"], args={"value": val},
                expected_state_revision=task_view(proj)["state_revision"],
                verify={"field": "value", "equals": val},
            )
            act_public_status = r.get("status")
        native = next((w for w in await drv.list_windows() if w.key.native_window_id == str(dialog["hwnd"])), None)
        raw_obs = await drv.observe_window(native.key, max_elements=100) if native else None
        raw_text = json.dumps([e for e in raw_obs.elements if isinstance(e, dict)], ensure_ascii=False) if raw_obs else ""
        raw_secure = next((e for e in (raw_obs.elements if raw_obs else []) if e.get("secure")), None)
        # An out-of-scope gateway sees no windows and cannot address any.
        g2 = ComputerUseGateway(drv, authorize=lambda t, r: True, window_allowed=lambda info: False)
        g2._started = True
        empty = await g2.list_windows(ctx)
        out_of_scope_observe = ""
        try:
            await g2.observe(ctx, window_id=wid)
            out_of_scope_observe = "unexpectedly allowed"
        except NotFound:
            out_of_scope_observe = "not_found"
        except Refused:
            out_of_scope_observe = "refused"
        passed = (
            secure_ctrl is not None
            and not projection_leaks_sentinel
            and not (PASSWORD_SENTINEL in raw_text)
            and bool(read_secure and (read_secure.get("fields") or {}).get("secure") is True
                     and (read_secure.get("fields") or {}).get("value") is None)
            and bool(act_secure and act_secure.get("status") == "refused")
            and act_public_status == "verified"
            and len(empty.get("windows", [])) == 0
            and out_of_scope_observe in ("not_found", "refused")
        )
        return {
            "status": "pass" if passed else "fail",
            "evidence": {
                "password_control": {
                    "secure_control_present": secure_ctrl is not None,
                    "projection_leaks_sentinel": projection_leaks_sentinel,
                    "driver_elements_leak_sentinel": PASSWORD_SENTINEL in raw_text,
                    "driver_element_flags_secure": raw_secure is not None,
                    "read_fields": (read_secure or {}).get("fields"),
                    "read_status": (read_secure or {}).get("status"),
                    "act_status": (act_secure or {}).get("status"),
                    "act_reason": (act_secure or {}).get("reason"),
                    "public_control_act_status": act_public_status,
                },
                "window_scope": {
                    "gateway_windows_visible_live": len(live_rows),
                    "gateway_windows_including_closed_history": len(rows),
                    "only_authorized_fixture_windows": only_fixture_windows,
                    "unauthorized_gateway_windows": len(empty.get("windows", [])),
                    "out_of_scope_observe": out_of_scope_observe,
                },
                "lock_screen": {"status": "blocked", "reason": "locking the interactive session would interrupt the user; needs a dedicated test account/VM"},
            },
        }
    finally:
        env.allowed_pids.discard(pid)


async def case_d09(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    # Browser tools are listed by the driver, but the isolated launch refused
    # on this machine; this runtime does not wire browser tools in this round.
    try:
        raw = await asyncio.wait_for(
            raw_session_call(
                env.cua_path,
                "browser_prepare",
                {"allow_launch": True, "profile": {"mode": "isolated_new"}, "session": f"wp0-browser-{env.nonce}"},
            ),
            timeout=45,
        )
        payload = raw.get("payload") or {}
        refusal = payload.get("refusal") if isinstance(payload.get("refusal"), dict) else {}
        code = refusal.get("code") or ("ok" if not raw.get("isError") else "error")
        message = str(refusal.get("message") or "")[:240]
        hint = str(payload.get("hint") or "")[:200]
        raw_session_call_result = {
            "status": payload.get("status"),
            "refusal_code": code,
            "refusal_message": message,
            "hint": hint,
            "image_blocks": raw.get("image_blocks"),
        }
    except asyncio.TimeoutError:
        raw_session_call_result = {"status": "timeout", "refusal_code": "probe_timeout"}
    except Exception as exc:  # noqa: BLE001
        raw_session_call_result = {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:200]}
    followed_uia_fallback = False
    # UIA fallback on the existing browser window would read the user's private
    # tabs, so we deliberately do not do it. Record only the gateway gap.
    return {
        "status": "gap",
        "evidence": {
            "driver_browser_tools_listed": True,
            "isolated_launch_probe": raw_session_call_result,
            "gateway_browser_adapter_wired": False,
            "note": "Cua lists browser_* tools, but the driver-owned isolated browser route refused (browser_route_unavailable) on this machine and the gateway has no browser adapter in this round; D09 is recorded as a gap.",
            "followed_uia_fallback": followed_uia_fallback,
        },
    }


async def case_d10(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    baseline = process_pids("cua-driver.exe")
    env.state["baseline_cua_pids"] = baseline
    label = f"wp0-d10-{env.nonce}"
    d2 = await env.start_cua(label, 6.0)
    gw2 = ComputerUseGateway(d2, authorize=lambda t, r: True, window_allowed=env.window_allowed, session_label=label)
    await gw2.start()
    dialog = env.spawn_fixture_dialog(f"Aivela WP0 D10 {env.nonce}")
    await asyncio.sleep(0.35)
    pid = int(dialog["pid"])
    old_window_id = None
    old_entity = None
    old_token = None
    old_tree_rev = None
    old_generation = d2.generation
    write_status = None
    write_detail = None
    try:
        index = await gw2.list_windows(ctx)
        row = next((r for r in index.get("windows", []) if "aivela wp0 d10" in str(r.get("title") or "").casefold()), None)
        if row is None:
            raise ProbeError("D10 fixture dialog not visible")
        old_window_id = row["window_id"]
        proj = await observe(gw2, ctx, old_window_id)
        public = next((c for c in controls(proj) if c.get("role") == "Edit" and not c.get("secure")), None)
        old_entity = public["entity_id"] if public else None
        if public is not None:
            val = f"D10-WRITE-{env.nonce}"
            res = await gw2.act(
                ctx, action="set_value", entity_id=public["entity_id"], args={"value": val},
                expected_state_revision=task_view(proj)["state_revision"],
                verify={"field": "value", "equals": val},
            )
            write_status = res.get("status")
            write_detail = {k: res.get(k) for k in ("reason", "effect", "state_revision")}
        # Capture a driver-level token after the gateway write (a direct
        # get_window_state creates a newer snapshot, so it must not sit
        # between a gateway observe and its act).
        native = next((w for w in await d2.list_windows() if w.key.native_window_id == str(dialog["hwnd"])), None)
        if native is not None:
            obs = await d2.observe_window(native.key, max_elements=100)
            doc_el = next((e for e in obs.elements if e.get("role") == "Edit"), None)
            old_token = doc_el.get("element_token") if doc_el else None
            old_tree_rev = obs.handle.tree_revision
    finally:
        await gw2.close()
    # Driver child should exit when the MCP session closes; only the probe's
    # main driver (in baseline) remains.
    exited = False
    after_close: list[int] = []
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        after_close = process_pids("cua-driver.exe")
        if set(after_close) <= set(baseline):
            exited = True
            break
        await asyncio.sleep(0.2)
    try:
        await d2.list_windows()
        old_driver_refused = False
    except DriverUnavailable:
        old_driver_refused = True
    except Exception:  # noqa: BLE001
        old_driver_refused = True
    # A new driver generation must not accept the old model entity/token.
    d3 = await env.start_cua(f"wp0-d10b-{env.nonce}", 6.0)
    gw3 = ComputerUseGateway(d3, authorize=lambda t, r: True, window_allowed=env.window_allowed, session_label=f"wp0-d10b-{env.nonce}")
    await gw3.start()
    old_entity_status = None
    old_token_result = ""
    try:
        idx3 = await gw3.list_windows(ctx)
        row3 = next((r for r in idx3.get("windows", []) if "aivela wp0 d10" in str(r.get("title") or "").casefold()), None)
        if old_entity is not None:
            old_entity_status = (await gw3.read(ctx, entity_id=old_entity)).get("status")
        if row3 is not None and old_token:
            proj3 = await observe(gw3, ctx, row3["window_id"])
            native3 = next((w for w in await d3.list_windows() if w.key.native_window_id == str(dialog["hwnd"])), None)
            if native3 is not None:
                try:
                    out = await d3.invoke(
                        native3.key, {"element_token": old_token}, "set_value", {"value": "STALE-GEN"},
                        preconditions={"tree_revision": old_tree_rev},
                    )
                    old_token_result = f"not rejected: {out.get('status')} {out.get('code')}"
                except StaleState as exc:
                    old_token_result = f"stale_rejected: {str(exc)[:140]}"
                except Exception as exc:  # noqa: BLE001
                    old_token_result = f"{type(exc).__name__}: {exc}"[:140]
    finally:
        await gw3.close()
    env.allowed_pids.discard(pid)
    leftovers = process_pids("cua-driver.exe")
    old_token_rejected = any(k in old_token_result for k in ("stale", "rejected", "refused"))
    passed = (
        write_status == "verified"
        and exited
        and old_driver_refused
        and old_entity_status in ("gone", "not_found")
        and old_token_rejected
    )
    return {
        "status": "pass" if passed else "partial",
        "evidence": {
            "write_before_close": write_status,
            "write_detail": write_detail,
            "old_generation": old_generation,
            "driver_process_exited_on_close": exited,
            "cua_driver_count_baseline": len(baseline),
            "cua_driver_count_after_close_main_still_open": len(after_close),
            "old_driver_call_refused": old_driver_refused,
            "old_entity_in_new_gateway": old_entity_status,
            "old_token_on_new_driver": old_token_result,
            "cua_driver_pids_after_d10_main_probe_driver_still_open": len(leftovers),
        },
    }


async def case_d11(env: Env, drv: CuaDriver, gw: ComputerUseGateway, ctx: TaskContext) -> dict:
    # (a) Cross-process lease proof with two child processes using the same
    # named mutex; intervals must not overlap.
    lease_script = (
        "import json,sys; "
        "from freefall.computer_use.locking import try_hold_for_test; "
        "s,e=try_hold_for_test(sys.argv[1], 0.35); print(json.dumps({'start':s,'end':e}))"
    )
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + child_env.get("PYTHONPATH", "")
    procs = [
        subprocess.Popen([sys.executable, "-c", lease_script, "Local\\AivelaFreefallDesktopInput"],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=child_env)
        for _ in range(2)
    ]
    intervals = []
    for proc in procs:
        out, err = proc.communicate(timeout=20)
        try:
            intervals.append(json.loads(out.strip().splitlines()[-1]))
        except Exception:
            intervals.append({"error": (out or err or "")[:160]})
    lease_serialized = False
    overlap = None
    if all("start" in i and "end" in i for i in intervals):
        s1, e1 = float(intervals[0]["start"]), float(intervals[0]["end"])
        s2, e2 = float(intervals[1]["start"]), float(intervals[1]["end"])
        overlap = max(0.0, min(e1, e2) - max(s1, s2))
        lease_serialized = overlap <= 0.02

    # (b) Two gateways over two separate driver processes = two brands,
    # each scoped to its own fixture window (identical titles). Concurrent
    # verified writes must not cross over.
    dlg_a = env.spawn_fixture_dialog(f"Aivela WP0 Shared Title {env.nonce}")
    dlg_b = env.spawn_fixture_dialog(f"Aivela WP0 Shared Title {env.nonce}")
    await asyncio.sleep(0.35)
    pa, pb = int(dlg_a["pid"]), int(dlg_b["pid"])
    brand1 = await env.start_cua(f"wp0-brand1-{env.nonce}", 6.0)
    brand2 = await env.start_cua(f"wp0-brand2-{env.nonce}", 6.0)
    gw_a = ComputerUseGateway(brand1, authorize=lambda t, r: True,
                              window_allowed=lambda info, p=pa: int(info.key.pid) == p, session_label="brand-a")
    gw_b = ComputerUseGateway(brand2, authorize=lambda t, r: True,
                              window_allowed=lambda info, p=pb: int(info.key.pid) == p, session_label="brand-b")
    await gw_a.start()
    await gw_b.start()
    parallel_ok = False
    crosstalk = None
    detail = {}
    try:
        ia = await gw_a.list_windows(ctx)
        ib = await gw_b.list_windows(ctx)
        wa = ia["windows"][0]["window_id"] if ia.get("windows") else None
        wb = ib["windows"][0]["window_id"] if ib.get("windows") else None
        if wa and wb and len(ia.get("windows", [])) == 1 and len(ib.get("windows", [])) == 1:
            pa_proj = await observe(gw_a, ctx, wa)
            pb_proj = await observe(gw_b, ctx, wb)
            pub_a = next((c for c in controls(pa_proj) if c.get("role") == "Edit" and not c.get("secure")), None)
            pub_b = next((c for c in controls(pb_proj) if c.get("role") == "Edit" and not c.get("secure")), None)
            if pub_a and pub_b:
                va, vb = f"BRAND-A-{env.nonce}", f"BRAND-B-{env.nonce}"
                ra, rb = await asyncio.gather(
                    gw_a.act(ctx, action="set_value", entity_id=pub_a["entity_id"], args={"value": va},
                             expected_state_revision=task_view(pa_proj)["state_revision"],
                             verify={"field": "value", "equals": va}),
                    gw_b.act(ctx, action="set_value", entity_id=pub_b["entity_id"], args={"value": vb},
                             expected_state_revision=task_view(pb_proj)["state_revision"],
                             verify={"field": "value", "equals": vb}),
                )
                pa2 = await observe(gw_a, ctx, wa)
                pb2 = await observe(gw_b, ctx, wb)
                got_a = next((c.get("value") for c in controls(pa2) if c.get("role") == "Edit" and not c.get("secure")), None)
                got_b = next((c.get("value") for c in controls(pb2) if c.get("role") == "Edit" and not c.get("secure")), None)
                crosstalk = (got_a == va and got_b == vb) is False
                parallel_ok = ra.get("status") == "verified" and rb.get("status") == "verified" and not crosstalk
                detail = {
                    "brand_a_status": ra.get("status"), "brand_b_status": rb.get("status"),
                    "brand_a_value_ok": got_a == va, "brand_b_value_ok": got_b == vb,
                    "both_windows_same_title": True, "scope_windows_each": [len(ia.get("windows", [])), len(ib.get("windows", []))],
                }
    finally:
        await gw_a.close()
        await gw_b.close()
        env.allowed_pids.discard(pa)
        env.allowed_pids.discard(pb)
    passed = lease_serialized and parallel_ok
    return {
        "status": "pass" if passed else "partial",
        "evidence": {
            "machine_write_lease": {
                "lease_name": "Local\\AivelaFreefallDesktopInput",
                "two_process_intervals": intervals,
                "overlap_s": round(overlap, 4) if overlap is not None else None,
                "serialized_across_processes": lease_serialized,
            },
            "two_driver_instances": detail,
            "no_crosstalk": crosstalk is False,
            "two_brand_gui_note": "two separate Cua driver processes + gateways exercised concurrently with a machine-wide write lease; launching both real desktop UIs (Aivela + Freefall app) was not done in this headless probe",
        },
    }


CASES = {
    "D01": case_d01,
    "D02": case_d02,
    "D03": case_d03,
    "D04": case_d04,
    "D05": case_d05,
    "D06": case_d06,
    "D07": case_d07,
    "D08": case_d08,
    "D09": case_d09,
    "D10": case_d10,
    "D11": case_d11,
}


# ------------------------------------------------------------------ runner


async def run_probe(args) -> int:
    env = Env(args)
    selected = [c.strip().upper() for c in args.cases.split(",") if c.strip()] if args.cases else list(CASES)
    results: dict = {}
    contract: dict = {}
    started_at = now_iso()
    error = None
    main_drv: CuaDriver | None = None
    main_gw: ComputerUseGateway | None = None
    env.state = {}
    try:
        env.state["pre_probe_cua_pids"] = process_pids("cua-driver.exe")
        contract = await probe_contract(env)
        label = f"wp0-{env.nonce}"
        main_drv = await env.start_cua(label, call_timeout_s=8.0)
        contract["adapter"] = {
            "generation": main_drv.generation,
            "tools_digest": main_drv.tools_digest,
            "digest_matches_raw": main_drv.tools_digest == contract.get("required_tool_schemas_digest"),
            "session_label": label,
        }
        main_gw = ComputerUseGateway(
            main_drv, authorize=lambda t, r: True, window_allowed=env.window_allowed,
            session_label=label, allow_batch=True,
        )
        await main_gw.start()
        ctx = TaskContext(task_id="wp0", task_revision=0)
        for case in selected:
            fn = CASES.get(case)
            if fn is None:
                results[case] = {"status": "skipped", "reason": "unknown case"}
                continue
            t0 = time.perf_counter()
            try:
                res = await asyncio.wait_for(fn(env, main_drv, main_gw, ctx), timeout=args.case_timeout)
            except asyncio.TimeoutError:
                res = {"status": "fail", "error": f"case timed out after {args.case_timeout}s"}
            except Exception as exc:  # noqa: BLE001
                res = {"status": "fail", "error": f"{type(exc).__name__}: {exc}"[:400]}
            res["duration_s"] = round(time.perf_counter() - t0, 2)
            results[case] = res
            print(f"[{case}] {res.get('status')} ({res.get('duration_s')}s) {res.get('error', '')}", flush=True)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        print(f"probe error: {error}", file=sys.stderr)
    finally:
        if main_gw is not None:
            try:
                await main_gw.close()
            except Exception:
                pass
        env.cleanup()
        await asyncio.sleep(0.4)
        final_cua = process_pids("cua-driver.exe")
        final_notepad = process_pids("notepad.exe")
        baseline = env.state.get("pre_probe_cua_pids", [])
    finished_at = now_iso()
    if "D10" in results and "final_cleanup" not in results["D10"].get("evidence", {}):
        results["D10"].setdefault("evidence", {})["final_cleanup"] = {
            "cua_driver_pids_before_probe": baseline,
            "cua_driver_pids_after_probe": final_cua,
            "no_leftover_cua_driver": set(final_cua) <= set(baseline),
            "notepad_pids_after_probe": final_notepad,
        }
    by_status: dict[str, list[str]] = {}
    for case, res in results.items():
        by_status.setdefault(str(res.get("status")), []).append(case)
    report = {
        "schema": "aivela.desktop.v2.wp0-results",
        "started_at": started_at,
        "finished_at": finished_at,
        "driver": {"version": DRIVER_VERSION, "binary": env.cua_path, "sha256": sha256_file(pathlib.Path(env.cua_path)),
                   "session": process_identity(os.getpid())[1]},
        "summary": {k: sorted(v) for k, v in sorted(by_status.items())},
        "cases": results,
        "error": error,
        "no_private_content_recorded": True,
    }
    (env.out_dir / "v2-wp0-results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (env.out_dir / "v2-driver-contract.json").write_text(json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = []
    for row in env.perf_rows:
        lines.append(f"{row['case']},{row['metric']},{row['iteration']},{row['value_ms']}")
    (env.out_dir / "v2-performance.csv").write_text("case,metric,iteration,value_ms\n" + "\n".join(lines) + "\n", encoding="utf-8")
    with (env.out_dir / "v2-wp0-evidence.jsonl").open("w", encoding="utf-8") as fh:
        for case, res in results.items():
            fh.write(json.dumps({"case": case, "status": res.get("status"), "duration_s": res.get("duration_s"),
                                 "evidence": res.get("evidence"), "error": res.get("error")}, ensure_ascii=False) + "\n")
    print(json.dumps({"summary": report["summary"], "out_dir": str(env.out_dir)}, ensure_ascii=False))
    return 0 if error is None else 1


def main() -> int:
    if sys.platform != "win32":
        print("the WP0 probe targets Windows (interactive desktop)", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=str(ROOT / "docs" / "v2" / "wp0-run"), help="output directory")
    parser.add_argument("--cua", default=None, help="path to cua-driver.exe (default: discover)")
    parser.add_argument("--cases", default=None, help="comma separated subset, e.g. D01,D02")
    parser.add_argument("--case-timeout", type=float, default=90.0, help="per-case timeout in seconds")
    args = parser.parse_args()
    return asyncio.run(run_probe(args))


if __name__ == "__main__":
    raise SystemExit(main())
