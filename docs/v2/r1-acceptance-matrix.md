# V2-R1 Production Runtime — acceptance matrix

Date: 2026-12-22
Baseline: Aivela `30f1389` / Freefall `0f8dd5d` (dev), work branch `feat/v2-r1-runtime`.
Environment: Windows 11 (10.0.26300), interactive session 1, Python 3.12 venv,
Cua Driver 0.82.1. **No `opencode` binary and no DeepSeek credential exist in this
environment**, so every real UI → DeepSeek/OpenCode → MCP → task-control → Cua →
app → read-back → UI run is marked BLOCKED/NOT RUN below; the implemented layers
are covered by mock/wiring tests and the separate real-device Cua probe
(`docs/v2/v2-wp0-results.json`).

Status legend: PASS = exercised with evidence in this round; PARTIAL = some layer
verified, the named part not; BLOCKED = environment/tooling prevents the run;
NOT RUN = not attempted; UNSUPPORTED = deliberately not supported.

| ID | Scenario | Status | Evidence / note |
|---|---|---|---|
| V201 | Real UI → model → structured Notepad → save fixture → verify file, ×3 | BLOCKED (real model) / PARTIAL components | Runtime write path verified with a real Cua Driver set_value + read-back (D02/D03, `v2-wp0-results.json`); write-ahead journal verified by `tests/aivela/test_r1_runtime_v2.py`; Save-file task needs OpenCode + DeepSeek, absent here. |
| V202 | Calculator input/result | NOT RUN | No model loop; Cua UIA tools are generic (no app-specific script). |
| V203 | Two same-title windows, model picks/operates without crosstalk | PARTIAL | Real-device probe D01 PASS (structured driver, isolated writes); model selection not run. |
| V204 | Move/refresh window, stale token rejected, continue with new target | PARTIAL | Real-device probe D04 PASS (move, rebuild, close/reopen); gateway adds lease-inner refresh + expected revision; model re-plan not run. |
| V205 | Explorer create/organise test folder | NOT RUN | No real model loop; no Explorer fixture run. |
| V206 | Managed browser localhost form fill/readback | BLOCKED | `scripts/acceptance/v2_r3_browser_probe.py` → `docs/v2/r3-browser-probe.json`: Cua `browser_prepare` isolated_new refused `browser_route_unavailable`; Playwright install failed ENOSPC (D: 0 GB free) leaving an invalid driver runtime. No user browser profile touched. |
| V207 | Browser data → Notepad report | BLOCKED | Depends on V206; not run. |
| V208 | Excel (optional) | BLOCKED / optional | Office fixture not verified on this machine. |
| V209 | Progress question mid-task, revise requirement, old revision rejected | PARTIAL | Controller: read-only progress query does not start a task (existing tests); `update()` freezes attempt, bumps revision, rebinds only after `confirm_plan(True)`; `TaskControlServer` binds `attempt_id` per call; old attempt refused inside lease (tests). Real model steering not run. |
| V210 | Pause, user edits value, resume verifies and re-plans | PARTIAL | Pause freezes write attempt immediately; reads still allowed; `_resume` re-observes the structured window and requires fresh target + last action OK; `resume` creates a new attempt. Forcing a model re-plan on changed content and real user-edit E2E not run. |
| V211 | Crash/restart recovery without replay | PARTIAL | Write-ahead journal: `on_prepare` persists prepared+executing before dispatch; journal failure ⇒ invoke_count 0; driver exception after prepare ⇒ unknown; recovery `unfinished` exposed in `status.recovery`; `verify_last`/plan tests. Real process kill + restart E2E not run. |
| V212 | Two tasks + user working concurrently, two brands | PARTIAL | Machine-wide write lease + two driver instances (D11) verified; controller still serializes one active write task per origin (no multi-task queue yet); real two-brand GUI not run. |
| V213 | Password not read/written, malicious UI text no privilege, stale confirm, exact scope, preview/guide no write | PARTIAL | Real-device D08 PASS (password scrub/refusal + out-of-scope); write gate refuses dry-run/guide (tests); scope generation fencing tested; prompt treats screen text as data; adversarial model-driven prompt-injection E2E not run. |
| V214 | Real Stop / Esc×2 / takeover / disconnect rejects new writes; in-flight outcome honest | PARTIAL | Controller stop/cancel freezes attempt + releases binding; gateway lease revalidation returns refused without dispatch; cancellation after dispatch records unknown before re-raising; bridge clears overlay on disconnect. Real UI Stop/Esc run not performed. |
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
| Refresh coordinator idle without subscriptions; updates subscriptions on external change; coalesces burst; clears on task end | `test_refresh_coordinator_*` | PASS (mock driver) |
| Presentation events → watch → Rust overlay translation (invisible target, verified/failed/unknown, annotation kinds) | `tests/aivela/test_r1_runtime_v2.py`, `control_bridge.rs` tests | PASS |

## Not implemented / limitations

- Real DeepSeek/OpenCode end-to-end and real UI-clicked tasks: blocked by missing
  executable/credential; no PASS is claimed.
- Browser adapter (Playwright/Cua managed browser): blocked (see V206).
- Multi-task queueing / admission scheduler: not implemented; one active write task
  per origin remains, with the machine lease and attempt fencing preventing stale writes.
- WinEvent → refresh dirty-hint wiring: the coordinator supports `mark_dirty` and
  periodic subscribed refresh; the Rust WinEvent stream is not wired into it yet.
- Confirmation tokens bound to action digest: sensitive targets currently return
  `needs_confirmation` and are not executed; the separate Rust confirmation card
  remains the trusted approval path (not reworked in this branch).
