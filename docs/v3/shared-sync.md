# V3 shared modules — sync from Aivela (round 1)

Date: 2026-12-24 · Source: Aivela `dev` @ `ae4ff52` (V3 round 1) · Freefall `dev` base `12dd4cd`.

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
