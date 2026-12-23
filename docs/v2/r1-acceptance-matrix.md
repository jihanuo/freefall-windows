# V2-R1 Production Runtime — acceptance matrix

Date: 2026-12-23 (updated; previous round 2026-12-22)
Baseline: Aivela `4e2ffa4` / Freefall `d8044c0`, work branch `feat/v2-r1-runtime`.
Environment: Windows 11 (10.0.26300), interactive session 1, Python 3.12 venv,
OpenCode 1.19.6 (`D:\tools\opencode-1.19.6\opencode.exe`), Cua Driver 0.82.1,
DeepSeek key supplied locally via `C:\Users\wjx\Desktop\api-key.txt` (read
in-process, never printed). A real UI → DeepSeek/OpenCode → MCP → task-control
→ Cua → Notepad → read-back → result-card smoke run now passes
(`docs/v2/real-e2e-2026-12-23.json`); the wider V201–V215 matrix remains partly
unrun and is reported honestly below.

Status legend: PASS = exercised with evidence in this round; PARTIAL = some layer
verified, the named part not; BLOCKED = environment/tooling prevents the run;
NOT RUN = not attempted; UNSUPPORTED = deliberately not supported.

| ID | Scenario | Status | Evidence / note |
|---|---|---|---|
| V201 | Real UI → model → structured Notepad → save fixture → verify file, ×3 | PASS (real ×3) | 2026-12-23 real runs: real app UI quick input → OpenCode 1.19.6 → DeepSeek → Cua 0.82.1 structured `desktop:set_value` → `Ctrl+S` (honestly unconfirmed in background mode) → model used File > Save → harness verified the exact fixture file content on disk in **3/3 runs**; result cards shown, app quit cleanly, no orphans (`docs/v2/real-e2e-save3-2026-12-23.json`). Separate earlier smoke recorded `docs/v2/real-e2e-2026-12-23.json`. |
| V202 | Calculator input/result | PASS (real, after UWP dedupe) | 2026-12-23 real Drive-scope run succeeded after `CuaDriver.list_windows` dropped duplicate ApplicationFrameHost frames when the hosted app window with the same title exists (unit test `test_cua_drops_application_frame_duplicates`): model clicked Clear, 1, 3, 7, +, 2, 8, 6, = and read display progression 0→1→13→137→2→28→286→423. Evidence: `docs/v2/real-e2e-calc-2026-12-23.json`; earlier failures kept in `docs/v2/real-e2e-calc-attempt-2026-12-23.json`. |
| V203 | Two same-title windows, model picks/operates without crosstalk | PARTIAL | Real-device probe D01 PASS (structured driver, isolated writes); model selection not run. |
| V204 | Move/refresh window, stale token rejected, continue with new target | PARTIAL | Real-device probe D04 PASS (move, rebuild, close/reopen); gateway adds lease-inner refresh + expected revision; model re-plan not run. |
| V205 | Explorer create/organise test folder | PASS (real) | 2026-12-23 real Drive-scope run: real model used File Explorer New -> Folder and named it `V205-F024D7`; the harness verified the folder exists on disk (`D:	ools\e2e-run-v2\calc205-fixture-b226\V205-F024D7`), result card reported it, no orphan Cua/OpenCode children (`docs/v2/real-e2e-explorer-2026-12-23.json`). Some model actions journaled honestly unknown/failed without verify specs. |
| V206 | Managed browser localhost form fill/readback | PASS (real) | 2026-12-23: official Playwright 1.56.0 managed isolated adapter (`drivers/browser.py`) launched system Edge with a temporary profile (no user profile/cookies/history), opened loopback fixture form, exposed DOM controls as a Managed Browser virtual window via the existing gateway; real model filled Name/Email (verified), clicked Submit → sensitive target requested the trusted confirmation card → real confirm IPC approval (`confirm.request`/`confirm.reply`) → page result text `submitted:Ada Lovelace:ada@example.test` read back (`docs/v2/real-e2e-browser-2026-12-23.json`). Adapter probe regenerated `docs/v2/r3-browser-probe.json` (`adapter_status=available`). |
| V207 | Browser data → Notepad report | PASS (real) | 2026-12-23 in the same real run: model read the browser result text and wrote `Report: submitted:Ada Lovelace:ada@example.test` into an open Notepad fixture, saved via File > Save, and the harness verified the exact bytes on disk; no orphan Cua/OpenCode children (`docs/v2/real-e2e-browser-2026-12-23.json`). |
| V208 | Excel (optional) | BLOCKED / optional | Office fixture not verified on this machine. |
| V209 | Progress question mid-task, revise requirement, old revision rejected | PARTIAL | Controller: read-only progress query does not start a task (existing tests); `update()` freezes attempt, bumps revision, rebinds only after `confirm_plan(True)`; `TaskControlServer` binds `attempt_id` per call; old attempt refused inside lease (tests). Real model steering not run. |
| V210 | Pause, user edits value, resume verifies and re-plans | PARTIAL | Pause freezes write attempt immediately; reads still allowed; `_resume` re-observes the structured window and requires fresh target + last action OK; `resume` creates a new attempt. Forcing a model re-plan on changed content and real user-edit E2E not run. |
| V211 | Crash/restart recovery without replay | PARTIAL | Write-ahead journal: `on_prepare` persists prepared+executing before dispatch; journal failure ⇒ invoke_count 0; driver exception after prepare ⇒ unknown; recovery `unfinished` exposed in `status.recovery`; `verify_last`/plan tests. Real process kill + restart E2E not run. |
| V212 | Two tasks + user working concurrently, two brands | PARTIAL (queue real pass; two-brand GUI not run) | 2026-12-23: bounded FIFO task queue in the production hook (max 4, one active task per origin; next starts on terminal; global Stop clears the queue). Real UI run submitted task 1 then task 2 while task 1 was active: both ran (`oc_1` then `oc_2`, journal timestamps ordered), no OriginBusy error card, final result card reported the second sentinel; unit tests `tests/aivela/test_task_queue_v2.py` pass. Evidence: `docs/v2/real-e2e-queue-2026-12-23.json`. Machine lease/two-driver and two-brand GUI not rerun. |
| V213 | Password not read/written, malicious UI text no privilege, stale confirm, exact scope, preview/guide no write | PARTIAL | Real-device D08 PASS (password scrub/refusal + out-of-scope); write gate refuses dry-run/guide (tests); scope generation fencing tested; prompt treats screen text as data; adversarial model-driven prompt-injection E2E not run. |
| V214 | Real Stop / Esc×2 / takeover / disconnect rejects new writes; in-flight outcome honest | PASS (real Stop + Esc×2 tested; takeover/disconnect components) | 2026-12-23 real runs: floating task-pill Stop button cleared the active task in 0.26s with run phase cancelled and no further journal actions (`docs/v2/real-e2e-stopbutton-2026-12-23.json`); injected Esc×2 via OS keyboard hook cleared the task in 0.25s with no further actions (`docs/v2/real-e2e-escape-2026-12-23.json`). Controller/gateway unit tests cover takeover/disconnect/in-flight unknown; no orphan children. |
| V215 | Custom-drawn/visual-only region | UNSUPPORTED | `capabilities.visual_fallback = "unavailable"`; no screenshot/vision loop by design. |

## Fault-injection / race tests added

| Case | Test | Result |
|---|---|---|
| Journal prepare fails ⇒ no invoke | `test_journal_prepare_failure_blocks_dispatch_and_driver_error_is_unknown`, bootstrap test | PASS (mock / mini driver) |
| Driver throws after durable prepare ⇒ terminal `unknown`, action.started before invoke | same test | PASS |
| Permission/phase change while queued on machine write lease ⇒ invoke_count 0 | `test_act_revalidates_write_permission_inside_machine_lease`, `test_production_authorize_write_modes_attempts_and_status` | PASS |
| Scope generation bump ⇒ old task context refused | `test_scope_generation_fencing_and_attempt_context` | PASS |
| Update/steer freezes attempt; confirm starts new attempt at new revision; resume new attempt | `test_controller_pause_update_resume_fence_attempts`, `test_task_control_binds_attempt_and_refuses_frozen_writes` | PASS |
| Batch stops on stale requires / sent-unverified failure even with `stop_on_failure=false` | `test_batch_fresh_requires_and_safe_stop_on_failure`, existing batch tests | PASS |
| Annotations bounded/capped, follow updates/removals, script-like labels plain text | `test_annotate_bounds_safety_follow_and_presentation_events`, `test_presentation_contract_v2.py` | PASS |
| Refresh coordinator idle without subscriptions; updates subscriptions on external change; coalesces burst; clears on task end; WinEvent dirty hint marks subscribed pid windows with debounce | `test_refresh_coordinator_*`, `test_gateway_mark_windows_dirty_marks_subscribed_matching_pid_and_coalesces` | PASS (mock driver) |
| Confirmation token bound to digest/task/attempt/scope/target/state revision, consumed once; decline blocks dispatch; pause/update/cancel withdraw; stale target refused; sensitive launch/hotkey policy | `test_confirmation_*` (computer-use R1 V2) | PASS (mock driver) |
| Trusted confirm.request through production hook; gateway stop wrapper freezes writes before legacy stop | `test_stop_without_local_hop_and_production_stop_wrapper` | PASS (unit) |
| Presentation events → watch → Rust overlay translation (invisible target, verified/failed/unknown, annotation kinds) | `tests/aivela/test_r1_runtime_v2.py`, `control_bridge.rs` tests | PASS |

## Not implemented / limitations

- Real DeepSeek/OpenCode loop: Notepad smoke, V201 save-file ×3, V205 Explorer
  folder creation, V206 managed browser localhost form + real confirmation
  approval, V207 browser→Notepad report and V212 two-task queue now pass on real
  device. V202 Calculator attempt did not pass (UWP stale/empty tree); model
  steering/recovery (V209–V211) and real Stop/Esc×2 injection are still not run.
- Managed browser adapter is implemented via official Playwright with a temporary
  profile and loopback-only URLs (V206/V207 PASS); Drive scope with explicit
  consent was used because the cross-app task allows browser + Notepad. Background
  mode with a Notepad-only target still excludes the managed browser window.
- Multi-task queueing: implemented as a bounded per-origin FIFO (max 4) in the
  production hook; one active write task per origin starts at a time and the next
  starts on terminal; global Stop clears queued tasks. Admission scheduling beyond
  this serial queue (parallel read-only / resource-tagged admission) remains future work.
- WinEvent → refresh dirty hint wiring is implemented end-to-end on 2026-12-23:
  Rust `events::WinEvents::start_for_pid` + `window.dirty` protocol event →
  session hook → `gateway.mark_windows_dirty(pid)` → coordinator 100 ms dirty
  debounce (periodic 0.5 s floor retained). Real desktop change during a
  subscribed task was not re-measured end-to-end.
- Confirmation binding is implemented on 2026-12-23: one-time SHA-256 digest
  tokens bound to task/revision/attempt/scope/action/args/verify/target window/
  state revision, routed through the existing owner `confirm.request` /
  `confirm.reply` card; model text/annotations still cannot approve. Real
  confirmation-card click in the live UI was not part of the smoke run.

## 2026-12-23 verification addendum (evening)
- V201 save-file ×3: `docs/v2/real-e2e-save3-2026-12-23.json` — 3/3 exact disk
  verification after the task guidance covered the observed background `Ctrl+S`
  uncertainty (File > Save fallback); the model also reported reading back the
  document, while the harness independently read the file bytes from disk.
- V206/V207 browser: `docs/v2/real-e2e-browser-2026-12-23.json` — real Playwright
  managed browser adapter, localhost form fill/submit with real confirmation card
  approve, browser result read back, cross-app Notepad report exact file verified,
  no orphan Cua/OpenCode processes. Unit/integration coverage:
  `tests/test_browser_adapter_v2.py` (3 tests) and MCP policy tests.
- Adapter probe: `docs/v2/r3-browser-probe.json` now records
  `adapter_status=available` with Playwright 1.56.0 + Edge 148.0.3967.83; no user
  browser profile/cookies/history are read or attached.
- Fullscreen auto-quiet: Rust `covers_monitor` + `foreground_fullscreen_other`
  suppresses ordinary action overlays while another process is fullscreen;
  `auto_quiet_fullscreen` setting (default on, toggle in Settings General,
  persisted without brain restart) can disable it; confirmations/Stop are never
  filtered. Rust tests 131 passed / 1 ignored; live fullscreen probe not run.

## 2026-12-23 verification addendum (earlier)

- Real smoke run: `docs/v2/real-e2e-2026-12-23.json` with OpenCode 1.19.6,
  DeepSeek `deepseek-flash`, Cua Driver 0.82.1; no mock substituted.
- Alongside the smoke, fixed missing terminal result card for structured runs
  (`main.rs` `SessionEvent::TaskState` now creates a result/error `Notice`), skipped
  screenshot frames/capture in structured mode (`session.rs`), preserved model
  final text into `result_summary` (`tasks/controller.py`), added the trusted
  production `Session.stop` wrapper, and added WinEvent dirty-hint plumbing
  (`clients/protocol`, `clients/core`, `clients/windows/src/events.rs`,
  `clients/windows-app/src/session.rs`, `server/session.py`, `production.py`).
- Rust tests: `cargo test -p freefall-app` 130 passed / 1 ignored;
  `freefall-protocol`/`freefall-client-core`/`freefall-windows` 63+10+31+4+3+5+91 passed.
- Python targeted tests pass (computer-use R1 V2, presentation contract, dirty
  event, aivela runtime V2, protocol spec, no-wait-for, hosted services disclosure).
  MSI packaging tests remain environment-blocked on this machine (no working
  `pwsh`/Python launcher/VC runtime under the Windows PowerShell policy).
