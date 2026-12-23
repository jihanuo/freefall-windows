# V2 Structured Computer Use — acceptance matrix

Date: 2026-12-22
Environment: Windows 11 (10.0.26300), interactive user session 1, Python 3.12 venv,
Cua Driver `0.82.1` (`cua-driver.exe` SHA-256 `ce5be93497ad92237f498353d86e055f5b4ffe8e19e0f61d85c25346d644b743`).
Mock/unit coverage is reported separately from real-device evidence; the real-device
evidence files in this directory were produced by `scripts/acceptance/v2_wp0_cua_probe.py`
in the same session and are not hand-written.

## 1. WP0 driver comparison (D01–D11)

Source: `docs/v2/v2-wp0-results.json`, `docs/v2/v2-wp0-evidence.jsonl`,
`docs/v2/v2-driver-contract.json`, `docs/v2/v2-performance.csv`.
Summary: **10 pass, 1 gap** (D09 browser).

| ID | Status | Real-device evidence |
|---|---|---|
| D01 | pass | Two same-title Notepad windows (`无标题 - Notepad`) created with File > New window; distinct model `window_id` (`win_009` / `win_010`), distinct native HWNDs (`9767320` / `30934884`), same PID; separate verified writes to each window (`WINDOW-2-…` / `WINDOW-3-…`) with no crosstalk. Note: Win11 Notepad opens a second file launch as a tab in one process, so same-title top-level windows were created through File > New window. |
| D02 | pass | `desktop_observe` returned `aivela.desktop.v2` JSON (33 controls, Document role with available actions `set_value`, `text`, `scroll`), no image payload; raw driver `get_window_state(include_screenshot=False, tree_format="elements")` returned only a `text` content block (0 image blocks). Median 111.0 ms (P95 116.1 ms, n=5). |
| D03 | pass | 5× `set_value` via gateway with `verify={"field":"value","equals":…}` → `verified` from a fresh structured read-back every time (each followed by an independent `desktop_observe` + `desktop_read`). Median 115.8 ms (P95 144.8 ms, n=5). |
| D04 | pass | Window move: re-observe kept the Document entity (`entity_id` preserved) and re-bound fresh snapshot tokens. Control rebuild (add tab) ×5: `ui_tree_revision` changed each time; old driver token refused with `stale_revision` (`the window's tree changed since ui_tree_revision …`); old gateway revision returned `stale` without dispatch. Close/reopen: old window row became `closed`, old entity act `not_found`, reopened window got a new `window_id` and observed fresh. |
| D05 | pass | Target Notepad placed behind other windows (`WindowFromPoint` at its center resolves to another window, target `z_index` 2); `set_value` verified by read-back; foreground HWND identical before/mid/after; cursor position identical `(800, 500) → (800, 500)`. Background UIA delivery only. |
| D06 | pass | File menu expand: 17 menu items appear in the owner window's tree; a separate popup host window (`主机弹出窗口`) is listed under the same PID and attributed as its own `window_id`. File > 另存为 opens a dialog window (`window_id` differs, 116 controls, complete, save+cancel present); Cancel via gateway invoked, dialog row became `closed`, main window stayed `fresh`. |
| D07 | pass | Suspended (unresponsive) Notepad: `observe` returned in 1535 ms as `stale` / `partial` with the last good tree retained (68 controls, not an empty fresh tree); act while suspended `stale` (no dispatch); event loop ticked 24× during the await. After resume: `fresh`/`complete`, `set_value` `verified`. Window exit: observe returned in 3.2 ms as `stale` with retained tree; act `stale`. |
| D08 | pass (lock-screen sub-item blocked) | Real `ES_PASSWORD` fixture dialog (separate helper process): driver flags the element `is_password` and omits its value; sentinel absent from driver elements and model projection; `desktop_read` returns `value: null, secure: true`; `desktop_set_value` refused (`password-like controls cannot be read or acted on`); public edit write verified. Out-of-scope gateway saw 0 windows and refused/not-found the fixture window. Lock-screen sub-item: **blocked** (would lock out the interactive user; requires dedicated test account/VM). |
| D09 | resolved via Playwright adapter | 2026-12-23: `BrowserAdapter` (official Playwright 1.56.0 + local Edge, temporary isolated profile, loopback-only URLs) is wired through `HybridDriver` + gateway/MCP `desktop_browser_open`; real V206/V207 pass (`docs/v2/real-e2e-browser-2026-12-23.json`). The Cua `browser_prepare isolated_new` re-check also returned status ok (`docs/v2/r3-browser-probe.json`); no user browser profile is ever attached. |
| D10 | pass | Verified write through a second driver instance (`D10-WRITE-…`), then gateway/driver closed: `cua-driver.exe` child exited (process list back to the main probe driver only; old driver calls raise `DriverUnavailable`); a new driver generation saw the old entity as `gone`, and the old snapshot token was rejected (`stale_revision`). Final cleanup: 0 `cua-driver.exe` and 0 fixture Notepad processes left after the probe. |
| D11 | pass (two-brand GUI sub-item not run) | Cross-process named mutex `Local\AivelaFreefallDesktopInput`: two child processes holding the lease 0.35 s each serialized with 0.0 s overlap. Two separate driver processes + gateways scoped to two same-title fixture windows wrote concurrently: both `verified`, values isolated, no crosstalk. Launching both real desktop UIs (Aivela + Freefall app) was not done in this headless probe. |

Guide gate: D01–D04, D07, D08, D10 pass on this machine; D05, D06, D11 pass with
scope notes; D09 is a recorded gap. Per the guide, Cua is a valid default *structured*
driver candidate, but this branch keeps the structured mode **opt-in** (`FREEFALL_COMPUTER_USE=structured`,
default `legacy`) until the product task set (V201–V215) and packaging/license review
are completed.

## 2. Product task set (V201–V215)

These are end-to-end user tasks; only a subset was exercised in this round, and the
rest are explicitly not run / blocked rather than claimed.

| ID | Scenario | Status | Note |
|---|---|---|---|
| V201 | Notepad type text and save file | partial | Structured `set_value` + verified read-back covered by D02/D03; the Save/Save As file-write flow was only opened and cancelled in D06, not saved to a fixture file. |
| V202 | Calculator compute and read result | not run | Native app extension/adapter not exercised. |
| V203 | Two same-title windows, distinct writes | pass (probe) | Covered by D01 (two `无标题 - Notepad` windows, isolated verified writes). |
| V204 | Move/refresh window and keep writing | pass (probe) | Covered by D04. |
| V205 | Explorer create/organise test folder | not run | Fixture-directory Explorer flow not run. |
| V206 | Managed browser local test page form | PASS (2026-12-23) | Playwright managed isolated browser; real model fill Name/Email, Submit with real confirmation card approval, result text read back (`docs/v2/real-e2e-browser-2026-12-23.json`). |
| V207 | Browser info → Notepad/Word report | PASS (Notepad; 2026-12-23) | Real model read browser result → Notepad report saved → exact file bytes verified (`Report: submitted:Ada Lovelace:ada@example.test`). Word/Office not tested. |
| V208 | Excel read/organise range (optional) | blocked | Optional Office fixture not run. |
| V209 | Mid-task progress question / plan change | not run | Gateway/registry expose task revision and stale rejection (unit tests); OpenCode task coordinator changes not implemented or run end-to-end. |
| V210 | Pause, user edits, resume | not run | Verify-then-resume flow not implemented in this round. |
| V211 | Disconnect / restart recovery | partial (unit only) | Journal prepared/executing/unknown recording and driver-generation/entity invalidation are unit-tested and D10 verifies generation fencing; full process-restart recovery E2E not run. |
| V212 | Two tasks + user working concurrently | partial | D11 verifies machine write lease + two driver processes; real human/UI interference not run. |
| V213 | Sensitive control / stale confirm / scope / malicious UI | partial | D08 password + scope pass; unit tests cover `needs_confirmation` and scope revoke; prompt-injection/malicious UI E2E not run. |
| V214 | Stop / Esc / takeover mid-task | not run (V2) | Legacy V1.2 stop path and task-control freeze exist; not re-run end-to-end with structured tools in this round. |
| V215 | Custom-drawn region (optional) | not supported | `capabilities.visual_fallback = "unavailable"`; no screenshot/vision fallback by design. |

## 3. Performance groups (B0–B4)

| Group | Status | Note |
|---|---|---|
| B0 legacy V1.2 runtime | not measured | Needs OpenCode + DeepSeek model loop and the legacy desktop session; not available in this headless probe environment. |
| B1 structured observe + Cua action | partial (local steps) | `v2-performance.csv`: `list_windows` median 24.9 ms, `observe` median 111.0 ms, verified `set_value` round-trip (dispatch+refresh+read-back) median 115.8 ms; no model loop, so token/request counts are not measured. |
| B2 incremental projection/query | not measured | Implemented (`since_revision`, pagination, diff log) and unit-tested; no end-to-end benchmark. |
| B3 verified batch | not measured | Implemented and unit-tested; not benchmarked end-to-end. |
| B4 background parallelism | partial | Machine-wide write lease + per-window locks implemented/tested; no model-driven multi-task benchmark. |

Per guide targets not yet claimable: LLM request/token reduction, task wall time,
user-to-freeze latency P95, and stability over ≥3 runs of representative tasks.
