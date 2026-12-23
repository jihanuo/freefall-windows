# V2-R1 Production Runtime — development report

Date: 2026-12-22
Branch: `feat/v2-r1-runtime` (Aivela; shared package synced to Freefall Windows)
Baseline: Aivela `30f1389`, Freefall `0f8dd5d` (dev)
Driver: Cua Driver 0.82.1 (`cua-driver.exe` SHA-256 `ce5be93497ad92237f498353d86e055f5b4ffe8e19e0f61d85c25346d644b743`)

## What changed

### P0 write safety and fencing

- **Write-ahead journal** (`gateway.py`, `bootstrap.py`, `journal.py` reuse):
  `ComputerUseGateway` now takes `on_prepare`, called inside the machine lease
  and per-window lock after every precondition and immediately before
  `driver.invoke`. Bootstrap's `_journal_prepare` commits
  `record_prepared` + `mark_executing` durably; any journal error rejects the
  action with no dispatch. Cancellation or an unexpected driver exception after
  prepare records a terminal `unknown` before propagating (never failed/success).
  Terminal records update the same SQLite journal (`verified`/`failed`/`unknown`),
  never a second journal.
- **Lease-inner revalidation** (`gateway.py`): `act` re-runs authorization and
  the write gate (`authorize_write`), refreshes the window, re-resolves the
  entity, re-checks `expected_state_revision` and re-validates capability /
  password / sensitive rules after acquiring the machine write lease and the
  window lock. A pause/revise/stop/scope change that happened while queued
  returns `refused`/`stale` with zero driver invocations.
- **Immutable write attempts** (`tasks/actions.py`, `tasks/controller.py`,
  `task_control.py`): `ActiveWriteBindings` now stores an immutable
  `WriteBinding` with `attempt_id`, `task_revision`, `scope_generation`,
  `owner_generation` and `frozen`. Every `bind` creates a new attempt; `pause`,
  `update` (revision bump) and terminal states freeze/release the attempt;
  `confirm_plan(True)` / `resume` bind a fresh attempt. `TaskControlServer`
  builds the `TaskContext(task_id, task_revision, origin, attempt_id,
  scope_generation)` from the authenticated origin's current binding—never from
  model args—and refuses writes to a frozen attempt.
- **Write gate and scope** (`production.py`, `gateway.py`):
  `_make_authorize_write(slot)` requires the live owner session, task status
  `running`, confirmed plan, exact controller/runtime revision, current unfrozen
  attempt, and a writing mode: `background` requires a bound target app, `drive`
  requires explicit `consent`; `dry-run`/`guide` are read-only. `TaskContext`
  carries `scope_generation`; the gateway refuses a context whose generation no
  longer matches. `_window_filter_for` now compares the executable stem exactly,
  handles `ApplicationFrameHost` titles, and always excludes this process,
  `aivela`/`freefall` shells, `cua-driver*` and `opencode` windows (titles of
  the floating/overlay/confirm windows are excluded too).
- **Action ordering**: `act` → auth/admission → preflight → machine lease →
  window lock → re-auth/refresh/revalidate → durable prepare → presentation
  `action.started` → invoke once → refresh/read-back → terminal journal +
  `action.result` → release.

### P1 continuous environment + batch

- **RefreshCoordinator** (`computer_use/refresh.py`): bounded background
  coordinator over the existing registry/driver; only windows with active
  subscriptions are refreshed (default 0.5 s), dirty hints (`mark_dirty`)
  coalesce, no driver reads when idle, failures mark stale retaining the last
  good tree, follow annotations update from the same fresh observation and are
  removed on entity gone/stale. Gateway `start_refresh()` is started by
  bootstrap; `clear_task` drops subscriptions/annotations when a task ends
  (controller `on_terminal` hook); scope generation change/revoke reset the
  presentation hub.
- **Subscriptions**: `subscribe` stores task/attempt/scope metadata, renews an
  existing identical subscription instead of duplicating, and `subscription_view`
  resolves live values with `fresh`/`observed_at_ns`.
- **Batch** (`gateway.py`): each step re-checks the attempt/write gate, performs
  a fresh observation of its target, evaluates `requires` on that fresh state
  (never a stale cache), and uses the fresh revision when the step omits
  `expected_state_revision`. Any non-verified step stops the batch (including
  `stop_on_failure=false` for sent-but-unverified/unknown/stale); only
  definitely-not-sent failed/refused steps may continue when explicitly allowed.

### Presentation contract + annotations

- **`freefall.computer_use.presentation.PresentationHub`** produces the frozen
  v1 presentation schema (`docs/v2/r1-presentation-contract.md`) with bounded,
  sanitized events: `task.phase`, `action.started`, `action.result`,
  `annotation.upsert/remove/clear`, `scope.reset`, `needs_confirmation`.
  Production uses a unique `session_generation` per runtime start (epoch ms) so
  restarts replace old overlay generations.
- **`desktop_annotate`** model tool: `op` (upsert/remove/clear), `entity_id`,
  `annotation_id`, `kind` (outline/highlight/pointer/arrow/text/region),
  `style` (accent/info/success/warning/danger), bounded label (≤240 chars),
  `follow`, `ttl_ms` (500–8000); unknown fields/invalid enums rejected in
  `mcp.py`; gateway refuses password-like/stale/ambiguous entities and caps
  annotations per task (8) / globally (16). It is guidance only, never a write
  or confirmation.
- **TaskControlServer** appends presentation events to the existing bounded
  `watch` stream (`{"kind": "<event>", "presentation": {...}}`) and adds compact
  `computer_use` + `recovery` blocks to `status`.

### R4 pause / steer / resume

- Pause freezes the current attempt immediately; reads stay available.
- Update raises the revision, freezes the attempt and binds a new attempt only
  after the trusted plan confirmation.
- Resume re-observes the previously paused structured window (fresh target
  required) and checks the journal's last action through `Recovery.verify_last`,
  then starts a new attempt; the model is not given the old prompt/target back.
- Terminal states release the binding and call the controller `on_terminal`
  hook (gateway `clear_task`).

### R3 browser

`scripts/acceptance/v2_r3_browser_probe.py` re-checked the Cua
`browser_prepare isolated_new` route (refused `browser_route_unavailable` after
~25 s) and Playwright availability (package partially installed after pip
ENOSPC on the full D: drive; driver runtime invalid). Evidence:
`docs/v2/r3-browser-probe.json`. Managed browser adapter remains blocked; no
user profile is attached or read. V206/V207/D09 stay gaps.

### UI (paired V2-UI work on the same branch)

See `docs/v2/ui-development-report.md`, `docs/v2/ui-acceptance-matrix.md`,
`docs/v2/ui-fixture-manifest.json`, `docs/v2/screenshots/`.
Summary: native glass adapter (`glass.rs`: DWM system backdrop / legacy acrylic
with tint/solid fallback), material + feedback-mode settings and CSS tokens
(`ui/glass.css`), extended bounded annotations and virtual AI pointer/labels in
`ui/overlay.html` + `overlay.rs`/`session.rs`/`control_bridge.rs`/`main.rs`,
watch → overlay presentation bridge, headless Edge fixture screenshots.

## Tests

- Python: `pytest tests/aivela tests/test_computer_use_v2.py tests/test_computer_use_r1_v2.py tests/test_presentation_contract_v2.py -o addopts="" -q` → **307 passed, 1 skipped**.
- Rust: `cargo test -p freefall-app` → 130 passed, 0 failed, 1 ignored (see latest run); other workspace crates' results recorded in `docs/v2/r1-evidence.jsonl`.
- Real-device WP0 (previous round, still valid for Cua 0.82.1): 10 pass / 1 gap
  (`docs/v2/v2-wp0-results.json`).
- Real model E2E: 2026-12-22 state was blocked; 2026-12-23 real smoke passes
  (OpenCode 1.19.6 + DeepSeek + Cua 0.82.1; see `docs/v2/real-e2e-2026-12-23.json`).

## Not done / blocked

- Real DeepSeek + OpenCode + UI task loop: one real smoke passes (2026-12-23);
  save-file ×3, V202–V215 full real runs and B0–B4 E2E timings remain.
- Managed browser adapter (V206/V207): route still unavailable/not re-attempted.
- Multi-task queue/scheduler and background-parallel task classes.
- Released: WinEvent dirty hints are wired (Rust WinEvent → `window.dirty` →
  gateway/coordinator debounce) on 2026-12-23; real-desktop dirty-hint timing
  not separately measured.
- Released: confirmation-token binding to action digest (one-time token via
  existing trusted confirm card) and production stop wrapper freeze; real
  confirmation-card click not exercised in the smoke.
- Released: real glass/DWM verification on the running app (2026-12-23) found
  system backdrop/accent paint the whole padded HWND despite `SetWindowRgn`, so
  floating surfaces intentionally fall back to foreground tint/solid; see
  `docs/v2/glass-live-evidence.json` and `ui-development-report.md`.
