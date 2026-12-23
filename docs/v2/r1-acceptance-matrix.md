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
| V201 | Real UI → model → structured Notepad → save fixture → verify file, ×3 | PARTIAL (real smoke) | 2026-12-23 real run: real app UI quick input → OpenCode 1.19.6 → DeepSeek → Cua 0.82.1 structured `desktop:set_value` → Notepad text `V2R1-OK-7c31` read back → floating result card showed verified read-back; app quit cleanly, no orphan children (`docs/v2/real-e2e-2026-12-23.json`). The model's `set_value` had no gateway verify spec so the journal row is honestly `unknown` ("sent, result unverified"); save-to-file ×3 not run. |
| V202 | Calculator input/result | NOT RUN | No model loop; Cua UIA tools are generic (no app-specific script). |
| V203 | Two same-title windows, model picks/operates without crosstalk | PARTIAL | Real-device probe D01 PASS (structured driver, isolated writes); model selection not run. |
| V204 | Move/refresh window, stale token rejected, continue with new target | PARTIAL | Real-device probe D04 PASS (move, rebuild, close/reopen); gateway adds lease-inner refresh + expected revision; model re-plan not run. |
| V205 | Explorer create/organise test folder | NOT RUN | No real model loop; no Explorer fixture run. |
| V206 | Managed browser localhost form fill/readback | BLOCKED (not re-run) | Prior probe (`docs/v2/r3-browser-probe.json`): Cua `browser_prepare` isolated_new refused `browser_route_unavailable`; Playwright install failed when D: was full. Disk space is now ample, but the managed-browser route was not re-attempted this round; no user browser profile touched. |
| V207 | Browser data → Notepad report | BLOCKED | Depends on V206; not run. |
| V208 | Excel (optional) | BLOCKED / optional | Office fixture not verified on this machine. |
| V209 | Progress question mid-task, revise requirement, old revision rejected | PARTIAL | Controller: read-only progress query does not start a task (existing tests); `update()` freezes attempt, bumps revision, rebinds only after `confirm_plan(True)`; `TaskControlServer` binds `attempt_id` per call; old attempt refused inside lease (tests). Real model steering not run. |
| V210 | Pause, user edits value, resume verifies and re-plans | PARTIAL | Pause freezes write attempt immediately; reads still allowed; `_resume` re-observes the structured window and requires fresh target + last action OK; `resume` creates a new attempt. Forcing a model re-plan on changed content and real user-edit E2E not run. |
| V211 | Crash/restart recovery without replay | PARTIAL | Write-ahead journal: `on_prepare` persists prepared+executing before dispatch; journal failure ⇒ invoke_count 0; driver exception after prepare ⇒ unknown; recovery `unfinished` exposed in `status.recovery`; `verify_last`/plan tests. Real process kill + restart E2E not run. |
| V212 | Two tasks + user working concurrently, two brands | PARTIAL | Machine-wide write lease + two driver instances (D11) verified; controller still serializes one active write task per origin (no multi-task queue yet); real two-brand GUI not run. |
| V213 | Password not read/written, malicious UI text no privilege, stale confirm, exact scope, preview/guide no write | PARTIAL | Real-device D08 PASS (password scrub/refusal + out-of-scope); write gate refuses dry-run/guide (tests); scope generation fencing tested; prompt treats screen text as data; adversarial model-driven prompt-injection E2E not run. |
| V214 | Real Stop / Esc×2 / takeover / disconnect rejects new writes; in-flight outcome honest | PARTIAL | Controller stop/cancel freezes attempt + releases binding; gateway lease revalidation returns refused without dispatch; cancellation after dispatch records unknown before re-raising; bridge clears overlay on disconnect. 2026-12-23: production `Session.stop` wrapper now freezes `ComputerUseGateway` + active controller tasks before existing stop; unit test `test_stop_without_local_hop_and_production_stop_wrapper` passes. Real UI Stop/Esc×2 injection still not performed. |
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

- Real DeepSeek/OpenCode loop: one real smoke task now passes (Notepad replace +
  read-back + result card). Save-to-file ×3, Calculator/Explorer, real model
  steering/recovery, and real Stop/Esc×2 injection are still not run.
- Browser adapter (Playwright/Cua managed browser): blocked/not re-attempted (V206).
- Multi-task queueing / admission scheduler: not implemented; one active write task
  per origin remains, with the machine lease and attempt fencing preventing stale writes.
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

## 2026-12-23 verification addendum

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
