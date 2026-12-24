# V3 shared modules — sync from Aivela (round 1)

Date: 2026-12-24 · Source: Aivela `dev` @ `9711931` (V3 round 1) · Freefall `dev` base `12dd4cd`.

The V3 guide specifies integrating the shared runtime in Aivela first and then syncing the shared Python modules and tests to Freefall Windows. This sync covers the brand-free/shared layer only:

| Synced path | Change |
|---|---|
| `src/freefall/audio/streaming.py` | New: continuous voice event pipeline over existing `EnergyVAD`/sources/STT protocol (WAV replay, bounded ingress, speech events, incremental policy, playback generations, half-duplex echo guard) |
| `src/freefall/computer_use/context.py` | New: versioned context projection + contextual reference resolver (selection > pointer, recent annotation, stale/invalidated/revision handling, explicit coordinate spaces) |
| `src/freefall/computer_use/resources.py` | New: resource-aware lease scheduler foundation (read sharing, write exclusion, physical input exclusive, unknown serial, sorted acquisition, cancellable waits) |
| `src/freefall/computer_use/gateway.py` | Additive: final dispatch fence after journal/presentation awaits, immediately before `driver.invoke` |
| `src/freefall/computer_use/presentation.py` | Additive: annotation `response_id` + `invalidate_response()` |
| `scripts/acceptance/v3_capability_probe.py` | New read-only capability probe; output `docs/v3/reuse-probe.json` |
| `tests/test_v3_audio_streaming.py`, `tests/test_v3_context_fence.py`, `tests/test_v3_resources.py` | New shared tests |

**Not synced (Aivela-only in this round):** `aivela.integration.live_coordinator`, production routing, TaskControl/MCP `response_id` wiring and Aivela-specific tests. Freefall Windows does not carry the `aivela` Python package; its own live/agent layer is unchanged. No Freefall branding, upstream history, README or site claims were altered.

Verification in Freefall (2026-12-24):
`PYTHONPATH=src python -m pytest tests/test_v3_audio_streaming.py tests/test_v3_context_fence.py tests/test_v3_resources.py tests/test_presentation_contract_v2.py tests/test_computer_use_r1_v2.py tests/test_computer_use_v2.py -q` → **60 passed**.

Capability probe: `docs/v3/reuse-probe.json` (same machine: Cua Driver 0.82.1, OpenCode 1.19.6, Playwright 1.56.0, pywin32 312, WebView2 present; sherpa-onnx/Silero/Pipecat/PaddleOCR not installed).

This remains deterministic unit/component evidence only. Real microphone/ASR/TTS, real authorized-domain browser, Office COM and real multi-task runs are not claimed; see Aivela `docs/v3/acceptance-matrix.md` for the full status and gaps.

## Round 2 sync (2026-12-24)

Additional shared modules synced from Aivela `487498e` (V3 round 2):
- `src/freefall/audio/streaming.py` — sherpa-onnx 2.0.4 streaming adapter, model discovery, WAV replay helper
- `src/freefall/audio/tts.py` — local Windows SAPI TTS + cancellable TTS playback service
- `src/freefall/computer_use/context.py` — registry projection (`sync_registry`)
- `src/freefall/computer_use/drivers/browser.py` — explicit authorized-domain `BrowserUrlPolicy` (loopback default)
- `src/freefall/computer_use/gateway.py` — uses adapter browser URL validator
- `tests/test_v3_sherpa_asr.py`, `tests/test_v3_tts.py`, `tests/test_v3_browser_policy.py`, `tests/test_v3_context_registry.py`
- Probe refreshed: `docs/v3/reuse-probe.json` now reports sherpa-onnx installed and model available.

Verification: 80 tests passed in Freefall (`test_v3_audio_streaming`, `test_v3_sherpa_asr`, `test_v3_tts`, `test_v3_browser_policy`, `test_v3_context_fence`, `test_v3_context_registry`, `test_v3_resources`, `test_browser_adapter_v2`, `test_presentation_contract_v2`, `test_computer_use_r1_v2`, `test_computer_use_v2`). Aivela-only live coordinator/live turn loop/TTS reply orchestration remain Aivela-side; no real microphone, speaker playback/AEC, external website, Office COM or paid model run was performed.

## Round 3 sync (2026-12-24)

Synced from Aivela V3 round 3:
- `src/freefall/computer_use/drivers/office.py` — COM STA worker + Excel/Word content adapters and capability probe
- `src/freefall/events.py` — unified event envelope + sequenced stream with snapshot/consume/resync
- `tests/test_v3_office.py` (7), `tests/test_v3_events.py` (5)
- `scripts/acceptance/v3_office_smoke.py` — isolated hidden-instance Office smoke (synthetic temp docs; never attaches to user documents)
- Shared suite after round 3: **92 tests passed** in Freefall (80 previous + 12 new). Aivela's full V3 suite (including Aivela-only live coordinator/turn loop) is 129 passed.

Real Office COM smoke evidence lives in Aivela `docs/v3/runs/v3-office-com-2026-12-24.json` (isolated hidden Excel/Word instances; no user Office documents/processes touched/left). Office adapters are not yet wired into Gateway/MCP/journal/UI; EventStream is not yet wired into TaskControl watch.

## Round 4 sync — Phase 0 app coverage foundation (2026-12-24)

Synced from Aivela:
- `src/freefall/computer_use/apps/` (profile, adapter protocol, builtin profiles, capability probe, registry)
- `tests/test_v3_apps.py` (6 tests), `scripts/acceptance/v3_app_probe.py`
- `docs/v3/app-profiles.json`, `docs/v3/app-coverage.json` (read-only generated coverage baseline; 12 profiles A3/B3/C5/D1)
- Shared Office smoke evidence copied (`docs/v3/runs/v3-office-com-2026-12-24.json`) so profile evidence paths resolve in Freefall.

Freefall shared suite after round 4: **98 tests passed**. Probe outputs are read-only: no user windows, screenshots or documents inspected. Aivela full suite: 135 passed.

## Round 5 sync (2026-12-24)

Synced shared `presentation.py` and `gateway.py` changes from Aivela: action presentation events now carry optional `attempt_id` from Gateway records. Freefall existing presentation/gateway tests pass (shared suite remains 98 tests; Aivela full suite 138 tests including Aivela-only TaskControl event-stream wiring tests).

## Round 6 sync — Office tool surface (2026-12-24)

Synced from Aivela:
- `src/freefall/computer_use/office_tools.py` (new closed Excel/Word tool contract)
- `src/freefall/computer_use/gateway.py` (office_read/office_act, lazy adapters, confirmation summary override, error_kind in envelope)
- `src/freefall/computer_use/context.py` (sync_office projection + document_logical freshness)
- `src/freefall/computer_use/presentation.py` (browser/office action labels)
- `src/freefall/computer_use/drivers/office.py` (save_as keeps revision monotonic across SaveAs)
- `src/freefall/computer_use/apps/builtin.py` + `docs/v3/app-profiles.json` / `app-coverage.json` (office Gateway evidence, limits updated)
- `tests/test_v3_office_gateway.py` (5 shared tests), `scripts/acceptance/v3_office_gateway_smoke.py`, evidence `docs/v3/runs/v3-office-gateway-2026-12-24.json`

Freefall shared suite after round 6: **101 passed** (test_v3_* + test_computer_use_v2 + test_computer_use_r1_v2 + test_browser_adapter_v2). Aivela-only MCP policy/TaskControl wiring/tests are not in Freefall. Aivela V3/V2 regression: 158 passed. No user Office documents touched; smoke uses isolated hidden DispatchEx instances only.

## Round 7 sync — authorized-domain browser policy config + navigation guard (2026-12-24)

Synced from Aivela:
- `src/freefall/computer_use/drivers/browser.py` (`browser_policy_from_config`, `_drop_session`, post-action `_settle_navigation` policy check, session drop on redirect/launch/observe violation)
- `src/freefall/computer_use/gateway.py` (`capabilities["browser_policy"]`)
- `src/freefall/computer_use/apps/builtin.py` + `docs/v3/app-profiles.json` / `app-coverage.json` (managed-browser evidence/limits)
- `tests/test_v3_browser_policy.py` (2 new tests), `scripts/acceptance/v3_browser_authorized_smoke.py`, evidence `docs/v3/runs/v3-browser-authorized-2026-12-24.json`

Freefall shared suite after round 7: **103 passed**. Aivela-only bootstrap config wiring/MCP/TaskControl tests are not in Freefall. Aivela V3/V2 regression: 160 passed. Real smoke used public example.com with a temporary isolated profile; no user browser data touched.

## Round 8 sync — visual fallback MVP (2026-12-24)

Synced from Aivela:
- `src/freefall/computer_use/visual/` package (coords, capture, ocr, detector, marks, fusion, executor, fallback)
- `src/freefall/computer_use/gateway.py` (`visual_locate`/`visual_act`, default-off `visual_authorized`, `capabilities["visual_fallback"]`)
- `src/freefall/computer_use/apps/builtin.py` + `docs/v3/app-profiles.json` / `app-coverage.json` (`custom-drawn-test` C→C isolated-verified, visual-ocr evidence)
- `tests/test_v3_visual_fallback.py` (8 shared tests), `scripts/acceptance/v3_visual_fallback_smoke.py`, `scripts/acceptance/v3_app_probe.py` (visual probe), evidence `docs/v3/runs/v3-visual-fallback-2026-12-24.json`

Freefall shared suite after round 8: **111 passed** (test_v3_* + test_computer_use_v2 + test_computer_use_r1_v2 + test_browser_adapter_v2). Aivela-only MCP policy/TaskControl/journal flattening/bootstrap visual flag/tests are not in Freefall. Aivela V3/V2 regression: 171 passed. `rapidocr-onnxruntime==1.4.4` installed in D:\freefall\.venv (dev only, not bundled). Visual smoke captures only its synthetic Tk Canvas window; raw image never saved.

## Round 9 sync — ResourceScheduler wired into Gateway (2026-12-24)

Synced from Aivela:
- `src/freefall/computer_use/resources.py` (lease id assigned before reservation; release matches by lease id)
- `src/freefall/computer_use/gateway.py` (`scheduler`/`parallel_scheduling`/`scheduler_timeout_s`, `_action_guard`, derived resource leases for act/browser_open/office_act/visual_act, `resource_busy` refusal, `capabilities["resource_scheduler"]`)
- `tests/test_v3_scheduler_wiring.py` (5 shared tests)

Freefall shared suite after round 9: **116 passed**. Aivela-only bootstrap env wiring and tests remain Aivela-only. Aivela V3/V2 regression: 176 passed. Production queue remains serialized; parallel switch is Gateway-level opt-in only.

## Round 10 sync — browser domain env list from desktop settings (2026-12-24)

Synced from Aivela:
- `src/freefall/computer_use/drivers/browser.py` (`AIVELA_BROWSER_AUTHORIZED_DOMAINS` comma-separated exact hostnames in `browser_policy_from_config`; present-but-empty overrides data-dir file for loopback-only; same closed validation)
- `tests/test_v3_browser_policy.py` (env list / empty override / invalid wildcard assertions)

Freefall shared suite after round 10: **116 passed**. Aivela-only desktop Settings UI/Rust env wiring (visual fallback, browser domains, parallel scheduling) and brain bootstrap env wiring are not in Freefall. Aivela Rust tests 133 passed and release exe rebuilt; Aivela Python regression 176 passed.

## Round 11 sync — visual typing, browser real-site, OmniParser optional detector (2026-12-24)

Synced from Aivela:
- `src/freefall/computer_use/visual/executor.py`, `fallback.py`, `icon_detector.py` (new), `detector.py` — visual typing (`Win32VisualExecutor.type_text`, `VisualFallback.type_text`), optional OmniParser v3 `icon_detect_v3` detector (weights/torch external, mocked unit tests; `available=false` without torch), optional icon detector hook in `VisualFallback`
- `src/freefall/computer_use/gateway.py` — `visual_type` (shared)
- `src/freefall/computer_use/drivers/browser.py` — tab/document/frame-bound tokens, same-origin iframe support, cross-origin refusal, upload refusal, download policy/temp dir, popup/new-tab closure
- `src/freefall/computer_use/apps/builtin.py` + `docs/v3/app-profiles.json` / `app-coverage.json` — managed-browser and custom-drawn evidence/limits updated
- `tests/test_v3_browser_policy.py`, `tests/test_browser_adapter_v2.py`, `tests/test_v3_visual_fallback.py`, `tests/test_v3_visual_omniparser.py` (new), `scripts/acceptance/{v3_browser_realsite_smoke.py,v3_visual_typing_smoke.py,v3_omniparser_probe.py,v3_app_probe.py}`, evidence `docs/v3/runs/{v3-browser-realsite,v3-visual-typing,v3-omniparser-probe}-2026-12-24.json`

Freefall shared suite after round 11: **129 passed**. Aivela-only: desktop Settings UI/Rust fixes + screenshot E2E harness, MCP visual_type/TaskControl/journal keys, real DeepSeek/OpenCode E2E harness, pyproject `visual` extra + portable packaging changes. Aivela Python regression: **189 passed**; Rust app tests 133 passed; release/portable rebuilt. OmniParser weights and torch are not in Freefall venv or bundled.

## Round 12 sync — multi-tab browser, cross-process resources, Florence captioner (2026-12-24)

Synced from Aivela:
- `src/freefall/computer_use/drivers/browser.py` — per-tab state, same-scope tab adoption, `open_new_tab`/`focus_tab`/`close_tab`, cross-tab token rejection, opt-in subresource routing, `domcontentloaded` open
- `src/freefall/computer_use/locking.py`, `resources.py`, `gateway.py` — `NamedResourceMutex` + cross-process WRITE resource mutex (opt-in `cross_process_resources`), Gateway wiring/capability
- `src/freefall/computer_use/visual/icon_detector.py`, `florence_captioner.py` — optional MIT OmniParser v3 icon detector + optional Florence-2 captioner hook (external weights/deps, not bundled; fallback behavior unchanged)
- `src/freefall/computer_use/apps/builtin.py` + probe outputs — managed-browser/custom-drawn evidence/limits updated
- `tests/test_v3_browser_policy.py`, `tests/test_browser_adapter_v2.py`, `tests/test_v3_cross_process_resources.py` (new), `tests/test_v3_visual_captioner.py` (new), `scripts/acceptance/v3_browser_multitab_external_smoke.py, v3_browser_realsite_smoke.py, v3_visual_icon_smoke.py, v3_florence_captioner_probe.py`; evidence `docs/v3/runs/{v3-browser-multitab,v3-cross-process-resources,v3-florence-captioner,v3-visual-icon,v3-browser-realsite}-2026-12-24.json`

Freefall shared suite after round 12: **162 passed**. Aivela-only: Rust/UI desktop app (switchable styles, voice/subtitle/EventStream UI, settings/OmniParser switch), MCP/TaskControl/journal keys, task queue origin refactor and real-model E2E harness, packaging extras. Aivela Python regression **288 passed**; Rust app tests **138 passed**; release/portable rebuilt.
