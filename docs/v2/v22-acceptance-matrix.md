# Aivela V2.2 — Product Experience acceptance matrix

Date: 2026-12-23
Baseline: Aivela `b0d6624`, Freefall Windows `c513ce3` (dev); work delivered on `dev`.
Environment: Windows 11 10.0.26300, WebView2 159.0.4402.72, interactive session
1 but physical mouse hit-testing returns the shell LockScreenBackstopFrame in
this session (see U03), OpenCode 1.19.6, Cua Driver 0.82.1.

Status: PASS = exercised with reproducible evidence; PARTIAL = some layer
verified, remaining part named; BLOCKED = environment/tooling; DEFERRED =
explicitly left for future (no fake pass); NOT RUN = not attempted.

| ID | Case | Status | Evidence / note |
|---|---|---|---|
| U01 | Hidden / wake / collapse | PARTIAL | Existing interaction/reducer tests + `ui_snapshot.py` verifies floating bar visible and manager hidden on startup, quick input open/Escape close, settings close returns to floating, no residual overlay; hidden/tray wake real shortcut not re-run this round. |
| U02 | Theme & material fallback | PASS | `ui_snapshot.py` 13/13 baselines (light, dark settings, zh, onboarding, floating states) with mean diff 0.00 after V2.2 tokens; live glass probe `glass-live-evidence.json` shows no rectangular fog slab with tint fallback; high-contrast/solid fallback tests pass. |
| U03 | DPI / second display / anchor | PARTIAL / DEFERRED live | Pure placement/anchor tests cover negative coordinates, monitor changes and clamp; floating drag wiring added (`wireDrag` on icon/bar) and verified in Chromium DOM with stubbed IPC: >6 px movement sends `drag`, suppresses click, later click sends `open_quick`. Real OS drag/anchor save and mixed-DPI multi-monitor are Deferred: this session's WindowFromPoint returns `LockScreenBackstopFrame` and only one display exists. |
| U04 | Input & simulated voice during a run | PASS (simulated) / DEFERRED real voice | UI snapshot injects `task running + mic listening` and asserts the task pill stays visible with “Listening” plus progress; active-task text intents tested; real microphone/full-duplex/natural barge-in explicitly Deferred (no new voice provider). |
| U05 | Progress query | PASS | Existing read-only progress query tests + production submitter path; does not create or stop a task; real E05 evidence retained. |
| U06 | Modify & stop race | PASS | Active-task text intents route pause/resume/stop/revise (and ambiguous revise phrase asks clarification) through trusted `TaskControlServer._control`; attempt fencing/update/resume tests pass; real Stop button + injected Esc×2 clear the task with no further journal writes; old attempts cannot dispatch. |
| U07 | Confirmation & disconnect | PASS (components) | Confirmation token digest binding, stale/declined/expired refusal, runtime disconnect clearing capabilities/confirmations and reconnect not restoring old control are covered by tests; real confirm card approval exercised in V206 run. |
| U08 | Entity annotations | PASS (component/fixture) | Presentation contract fixtures + gateway annotate bounds/follow/remove/clear tests pass; overlay uses plain Canvas text; caps remain bounded 8/task/16 global (V2.2 suggested default visible 3 not enforced; recorded as a known tuning difference). Live Excel/Office not claimed. |
| U09 | Action feedback | PASS (component/fixture) | Action feedback separate IDs/TTL from semantic annotations; overlay fixture renders action outline/pointer/label; quiet/collaborative/guided filtering tests; no real pointer movement; action feedback does not block dispatch. |
| U10 | Website responsive & links | PASS | Aivela site checked by headless Edge/Playwright at EN/ZH × light/dark × 360/768/1440: 0 overflow, 0 broken images/anchors, 0 console/page errors, all interactions + mobile nav + reduced-motion + no-JS fallback pass (`docs/v2/v22-aivela-site-report.json`). Freefall site checked EN/ZH × 360/768/1440: no overflow, no broken images/anchors, no console errors, copy/demo/case controls and reduced-motion/no-JS pass (`docs/v2/v22-freefall-site-check.json`). Screenshots: `docs/v2/website-v22/` + `docs/v2/v22-website-evidence.json`. No external framework/CDN added; Freefall site is dark-theme only (existing design). |
| U11 | Claims evidence | PASS | Both brands have `docs/website-claims.md` with claim/evidence/status/allowed wording and prohibited wording; Aivela `docs/website-claims.md` and Freefall `docs/website-claims.md`. Every core case is labeled verified / structured fixture / concept preview; no fake installer downloads; OpenAI/Freefall non-affiliation and Aivela/Freefall differences stated. |
| U12 | Dual-repo build | PASS | Rust `freefall-app` 131 passed / 1 ignored; Python targeted suites 344 passed / 1 skipped; UI snapshot 13/13 baselines + AX-tree/auto-quiet/listening-running checks; `v22_floating_js_check.py` passed; both websites checked as U10; Aivela and Freefall `dev` builds/docs synced; sync mapping in `docs/v2/V2.2_PRODUCT_REPORT.md`. |

## Deferred / known limits

- Real human voice, natural full-duplex barge-in, live microphone PTT re-test.
- Mixed-DPI multi-monitor real-device verification (single display).
- External NVDA/Narrator run (Chromium AX tree verified instead).
- Native DWM acrylic/mica for padded floating windows (rejected; tint fallback kept).
- Release MSI/signing (toolchain/certificate unavailable on this host).
- Parallel resource-tag scheduling beyond the bounded per-origin serial FIFO queue.
- Overlay visible annotation default 3 (current bounded 8/task, 16 global).
