# V2 Structured Computer Use — test report

Date: 2026-12-22
Branch: `feat/v2-structured-cua` (Aivela) / `feat/v2-structured-cua` (freefall-windows)
Baseline: Aivela `94456b4` (Brand V3 merged), Freefall Windows `ffef387`
Driver: Cua Driver `0.82.1`, `cua-driver.exe` SHA-256 `ce5be93497ad92237f498353d86e055f5b4ffe8e19e0f61d85c25346d644b743`

## 1. What was implemented

Shared package `src/freefall/computer_use/` (brand-free, identical in both repos):

- `contracts.py` — frozen V2 contracts: `SCHEMA_VERSION="aivela.desktop.v2"`, `WindowKey`
  (pid + process start + native hwnd + lifecycle), `WindowInfo`, `SnapshotHandle`,
  `WindowObservation`, `ComputerDriver` protocol, typed action enum, status constants,
  password/sensitive helpers, typed exceptions.
- `drivers/cua.py` — `CuaDriver`: long-lived stdio MCP session over
  `cua-driver mcp --text-only`, contract validation (`REQUIRED_TOOLS` + schema digest),
  `list_windows`, structured `observe_window` (`include_screenshot=False`,
  `tree_format="elements"`), typed `invoke` (set_value/click/type_text/press_key/hotkey/
  scroll/launch + stale-revision refusal), `verify`, `discover_cua_driver`,
  `process_identity`, credential-stripping child env.
- `drivers/legacy.py` — `LegacyDriver`: explicit compatibility adapter for the old
  screenshot/`act` lines path; refuses structured element semantics, never fakes success.
- `environment.py` — `DesktopRegistry`: multi-window model registry, long-lived
  `entity_id` reuse by fingerprint, ambiguity detection, short-lived snapshot tokens,
  desktop/state revisions, diffs, `find`/`changes_since`, projection (`aivela.desktop.v2`),
  stale/gone/revoked state handling, degraded/partial observations keep the last good tree.
- `gateway.py` — `ComputerUseGateway`: authorized door for all model calls
  (authorize → resolve → revision check → capability check → sensitive/password check →
  machine write lease → driver invoke → refresh → native read-back verification →
  status/revision/result). Tools: list, observe, find, read, act, verify, wait, subscribe,
  batch (`requires` preconditions, `expect`, `stop_on_failure`, max 8).
- `locking.py` — `MachineWriteLease`: cross-process named mutex
  `Local\AivelaFreefallDesktopInput` + in-process async-friendly lock; `DesktopBusy`.
- `policy.py` — `ScopePolicy` (fail-closed authorize + window filter, scope generation).

Aivela integration (`src/aivela/integration/`):

- `task_control.py` — `desktop_*` ops on the authenticated loopback server; task id and
  revision are bound from the active write binding for the owner session, never from
  model arguments.
- `mcp.py` — structured tool set `STRUCTURED_TOOLS` (9 `desktop_*` tools + `freefall_stop`),
  fail-closed argument validation (rejects unknown/trust-injecting keys), structured tool
  registration in the restricted FastMCP server, `opencode_mcp_config` env writer,
  `assert_restricted` check.
- `mcp_server.py` — `bridge_from_env` reads `AIVELA_COMPUTER_USE`; structured mode
  requires the task-control entry.
- `bootstrap.py` — `Settings.computer_use` / `cua_driver_bin`; starts the gateway +
  Cua driver in structured mode, closes it on shutdown/cleanup, records actions in the
  task journal, exposes status (`computer_use`, `features`).
- `production.py` — `FREEFALL_COMPUTER_USE`, `FREEFALL_CUA_DRIVER_BIN`/`AIVELA_CUA_DRIVER_BIN`;
  target-app window filter (own PID always excluded, no placeholder identity);
  structured system prompt (`desktop_prompt(..., structured=True)`); passes the window
  filter into `bootstrap`.

Feature flags:

| Setting | Where | Default | Effect |
|---|---|---|---|
| `FREEFALL_COMPUTER_USE` | production runtime env | `legacy` | `structured` enables the gateway + structured MCP surface for the OpenCode task |
| `computer_use` | `Settings` / config dict | `legacy` | same for direct `bootstrap()` callers |
| `AIVELA_COMPUTER_USE` | MCP child env (written automatically) | unset/`legacy` | `structured` registers only `desktop_*` + `freefall_stop` |
| `FREEFALL_CUA_DRIVER_BIN` / `AIVELA_CUA_DRIVER_BIN` | env | discover | explicit `cua-driver.exe` path |
| `FREEFALL_CUA_DRIVER_BIN` path fallback | `discover_cua_driver` | — | PATH, app-relative, `%LOCALAPPDATA%`, `~/.cua-driver`, `D:/tools/cua-driver-<ver>` (dev) |

Rollback: unset `FREEFALL_COMPUTER_USE` or set `legacy`; the V1.2 `observe`/`act` tools
and runtime are unchanged.

## 2. Automated tests (mock / unit, no OS input)

Command: `./.venv/Scripts/python.exe -m pytest tests/aivela tests/test_computer_use_v2.py -o addopts="" -q`
Result: **290 passed, 1 skipped** (291 collected).

Coverage highlights:

- `tests/test_computer_use_v2.py` (24 tests): registry identity/diff/entity stability,
  late observation refused, failed and degraded-empty partial observation keep tree +
  mark stale, ambiguous fingerprints never resolve, closed window gone, scope generation
  clears state; gateway authorization default-deny, projection schema/pagination/query
  without private identifiers, find/read/password scrub, set_value verified read-back,
  unverified ≠ success, stale expected revision not dispatched, strict-mode
  confirmation, password refusal, verify/wait satisfied/unsatisfied/unknown on partial
  trees, batch requires/stop-on-failure/max 8/verified sequence, subscription upsert
  and removal, scope revoke, machine-lease serialization and busy refusal,
  `normalize_element` password scrub, legacy adapter explicit-only semantics.
- `tests/aivela/test_computer_use_wiring_v2.py` (27 tests): structured policy
  registration/rejection, structured MCP server tool listing + dispatch, legacy surface
  unchanged, task-control desktop ops bind task context from origin and ignore model
  task/revision fields, missing gateway → `ActionRefused`, driver errors mapped;
  `bridge_from_env` structured/legacy/invalid modes; OpenCode config env flag and
  restriction config; `Settings.from_config`; production `_parse_config`,
  `_window_filter_for` (target app only, own PID excluded); bootstrap starts/closes the
  gateway in structured mode and leaves legacy untouched.
- Existing R1/R2/V1.2 suites under `tests/aivela/` (backend, task control, dispatch,
  journal, recovery, MCP permissions, etc.) still pass.
- `tests/test_computer_use_v2.py` and the wiring tests use the scripted `FakeDriver` /
  stubs: these are **mock validation**, not real-device evidence.

## 3. Real-device evidence (WP0, no LLM)

Command: `./.venv/Scripts/python.exe scripts/acceptance/v2_wp0_cua_probe.py --out docs/v2`
Result: **10 pass, 1 gap** (D01–D08, D10, D11 pass; D09 browser gap).
Outputs: `docs/v2/v2-driver-contract.json`, `docs/v2/v2-wp0-results.json`,
`docs/v2/v2-wp0-evidence.jsonl`, `docs/v2/v2-performance.csv`.
Matrix and per-case evidence: `docs/v2/v2-acceptance-matrix.md`.

Key measurements from the probe (real Cua Driver 0.82.1, Notepad + dedicated fixture
dialog, temp files under `%TEMP%`):

- Tool surface: 60 tools; all 11 required tools present; schema digest
  `03fb473e0151adee07a8316d9a2539f3` matches the adapter digest.
- Text-only contract: `mcp --text-only` + `include_screenshot=False` returned
  `structuredContent` with 0 image content blocks (only `text` block type).
- `list_windows` median 24.9 ms (P95 27.6 ms, n=5); `observe` median 111.0 ms
  (P95 116.1 ms, n=5); verified `set_value` (dispatch + refresh + read-back) median
  115.8 ms (P95 144.8 ms, n=5).
- Suspended process: observe bounded at ~1.5 s, marked `stale`/`partial`, retained the
  last good 68 controls; event loop responsive (24 ticks); after resume `fresh` and
  writes verified again.
- Password fixture: sentinel never left the fixture process into model projection;
  driver marks `is_password`, gateway read returns `value: null, secure: true`, act
  refused.
- Driver close: child process exited; new driver generation rejected old token
  (`stale_revision`); no `cua-driver.exe` or Notepad fixture processes left after run.
- Two-process write lease: 0.0 s overlap between two 0.35 s holders; two driver
  processes writing to two same-title fixture windows both verified with no crosstalk.

## 4. Not run / blocked / known limitations (honest list)

- **OpenCode + DeepSeek end-to-end**: not run. No `opencode` binary on PATH and no
  DeepSeek credential in this probe environment. The structured MCP surface, config
  generation and task-control wiring are unit/wiring-tested; a real model-driven task
  (V201, V209–V214, B0/B3) still needs the production environment.
- **D09 browser**: Cua's `browser_prepare` isolated launch refused
  (`browser_route_unavailable`: no loopback DevTools endpoint before timeout); the
  gateway does not wire `browser_*` tools in this round. V206/V207/B2/B3 remain gaps.
- **D08 lock screen**: not tested (would lock the interactive user session; needs a
  dedicated test account/VM).
- **D11 two-brand GUI run**: two driver processes + gateways were exercised concurrently
  with the machine lease; launching both real desktop apps was not done in this headless
  probe.
- **WP5 task coordination**: subscriptions, action journal sink, entity/revision fencing,
  per-window locks and machine write lease are implemented. A full task scheduler/
  admission gate, pause/steer/verify-then-resume, and background-parallel task classes
  are not implemented in this round (V209/V210/V214 not run end-to-end).
- **WP6 native/browser adapters**: only the Cua UIA structured driver is wired. No
  Playwright/Windows-MCP/browser adapter, no app-capability routing, no visual fallback
  (projection reports `capabilities.visual_fallback="unavailable"`; V215 unsupported).
- **WP7 UI/packaging**: runtime status includes `computer_use` (enabled/mode/capabilities)
  and the structured prompt is selected when the flag is on, but there is no new UI
  toggle/confirm-card change in this branch; Cua binaries are not bundled in the app
  package yet (see `third_party/manifest.json` for packaging/notice policy).
- **Win11 Notepad session restore**: Notepad reopens previous tabs/windows on launch,
  including fixture tabs from earlier runs on a developer machine. The probe uses unique
  fixture basenames and set-diffs so results are deterministic, and all fixture processes
  are killed; a dedicated clean test account/VM is still the recommended acceptance
  environment.
- **Probe side note**: `get_window_state` snapshots are single-latest per window in Cua;
  a direct driver observation between a gateway observe and its act invalidates the
  earlier token (by design; the probe captures raw tokens only after gateway actions and
  documents driver-level stale refusal separately).

## 5. Reproduce

```powershell
# venv at D:\aivela\aivela\.venv
.\.venv\Scripts\python.exe -m pytest tests/aivela tests/test_computer_use_v2.py -o addopts="" -q
.\.venv\Scripts\python.exe scripts\acceptance\v2_wp0_cua_probe.py --out docs\v2
# structured mode (opt-in):
$env:FREEFALL_COMPUTER_USE = "structured"
$env:FREEFALL_CUA_DRIVER_BIN = "D:\tools\cua-driver-0.82.1\cua-driver.exe"
```

Contract files: `docs/v2/v2-driver-contract.json` (driver), `docs/v2/v2-mcp-tools.json`
(model-facing tool surface & trust binding), `third_party/manifest.json` (dependency
provenance/license/hashes/update policy), `THIRD_PARTY_NOTICES.md` (notices).
