# V2-UI Ambient Glass & Live Overlay — acceptance matrix

Date: 2026-12-23 (updated; previous round 2026-12-22)
Environment: Windows 11 build 26300, WebView2 159.0.4402.72, interactive
session 1, single display (125% scale), OpenCode 1.19.6 + DeepSeek smoke
available, Cua Driver 0.82.1. Live glass material was probed in the real
running app over a synthetic Edge gradient backdrop
(`docs/v2/glass-live-evidence.json`); real joint smoke now passes
(`docs/v2/real-e2e-2026-12-23.json`).

| ID | Check | Status | Evidence / note |
|---|---|---|---|
| UI01 | Static small icon ↔ hidden | PARTIAL (fixture/unit) | Existing `interaction.rs` idle visibility + new glass icon styling; headless fixture `floating-icon-dark.png`; real click/hide/tray cycle not re-run. |
| UI02 | Click/shortcut opens input bar, typing, Esc, no home popup | PARTIAL | Existing quick window and `floating.js` input flow preserved; fixture `floating-bar-light.png`; real keyboard/IME/Esc run not re-performed. |
| UI03 | Acrylic/solid toggle, drag, light/dark, no white flash/black edge | PARTIAL (material fallback verified; drag not re-run) | Live probe 2026-12-23: DWM Acrylic (backdrop 3) and Mica (2) paint the whole padded HWND despite `SetWindowRgn`; legacy accent policy likewise ignores the region, producing a fog slab. Per guide rule, floating surfaces now fall back to readable foreground `tint`/`solid`; `data-material` reports the applied kind (`effective_css`). Region clipping from visible pill/card shapes is applied via `SetWindowRgn`. Screenshots `docs/v2/screenshots/glass-live-tint.png` and `glass-live-native-fog.png`; detail in `docs/v2/glass-live-evidence.json`. Light/dark/solid fixtures remain; live drag not re-run. |
| UI04 | Inject feedback while user types in fixture: foreground/keyboard/cursor unchanged | PARTIAL | Prior WP0 D05 real-device background write left foreground HWND and cursor unchanged; new overlay is click-through/no-activate; real feedback injection during user typing not run. |
| UI05 | action started/result verified/unknown distinguishable | PASS (fixture + Rust unit) | `control_bridge.rs` translation test; headless overlay fixture `overlay-kinds-*.png` shows pointer/outline/highlight/arrow/labels; verified=success, failed=danger, unknown/unverified=warning. |
| UI06 | Burst of actions, clear then stale upsert not revived, idle loop stops | PASS (unit) / PARTIAL (browser timing) | Existing overlay generation/seq/clear gating kept; annotation cap 16 + eviction; expiry deletes; no rAF when empty by existing loop. Rust/Python tests cover clear/seq; browser burst performance not measured. |
| UI07 | Entity move/close/occlude/expire/scope revoke updates or clears | PARTIAL | Python `annotate` follow updates/removals + scope reset events tested; overlay `action.started` invisible target no geometry; real moving window UI E2E not run. |
| UI08 | Dual monitor mixed DPI 100/125/150%, negative coords, hotplug | BLOCKED / NOT RUN | Only one display in this session; existing path-2 global physical pixel math and overlay positioning preserved; mixed-DPI multi-monitor not tested. |
| UI09 | Risk confirmation card timeout/decline/approve revision change | PARTIAL | Existing independent `confirm.html` untouched (not reworked); annotations/tools cannot open/approve it; stale confirm handled by controller revision checks; real card run not re-performed. |
| UI10 | Stop/Esc×2/takeover/disconnect; overlay clears; old task gone | PASS (real Stop + Esc×2; take/disconnect unit) | 2026-12-23: real floating Stop button cancelled the active task and cleared the pill in 0.26s; injected Esc×2 stopped the session and cleared the pill in 0.25s; no further journal actions, no orphans (`docs/v2/real-e2e-stopbutton-2026-12-23.json`, `docs/v2/real-e2e-escape-2026-12-23.json`). |
| UI11 | quiet/default/guided modes; fullscreen/focus reduces prompts; Stop/confirm always reachable | PARTIAL (fullscreen + Focus Assist detection implemented) | `feedback_mode` persisted/tested; quiet filters action overlay; guided/collaborative pass annotations; `auto_quiet_fullscreen` (Settings General switch, default on, persisted) suppresses ordinary action overlays when another app covers its monitor or `SHQueryUserNotificationState` reports busy/fullscreen/presentation/Focus Assist/quiet hours; Stop/confirm never filtered. Pure geometry/notification-state mapping unit tests pass; live fullscreen/Focus-Assist task probe and a real Focus Assist toggle were not run. |
| UI12 | reduced-motion, high contrast, keyboard, screen reader | PARTIAL (AX tree + keyboard verified) | `data-reduced-motion`, `prefers-reduced-motion`, `forced-colors`, `focus-visible`, keyboard handlers preserved; material falls back under high contrast. 2026-12-23 ui_snapshot passes Chromium accessibility-tree checks: floating button name “Ask Aivie…”, task Pause/Stop names, quick textbox accessible name matches visible language; fixed floating `aria-label` language sync (was stale OS language) and localized Send/Hold-to-talk labels. External screen reader (NVDA/Narrator) not installed/run. |
| UI13 | Offline start, no CDN/Node resident, no leftover windows | PARTIAL | Assets are `include_str!` composed into one document (glass.css registered in build.rs); Rust unit tests + cargo build. 2026-12-23: debug app launched offline (invalid brain URL) and rendered the floating pill; a real brain run quit cleanly with no leftover Cua/OpenCode children. Release packaging not rebuilt in this round. |
| UI14 | Two brands in parallel: icon/settings/hotkey/tray/task ownership independent, cross-brand events refused | PARTIAL (concurrent GUI smoke) | 2026-12-23: Aivela and Freefall debug apps ran concurrently under one APPDATA root with separate Aivela/ and Freefall/ settings files and independent windows (`Aivela Floating`/`Aivela Overlay` vs `Freefall`), no crash (`docs/v2/real-e2e-brands-2026-12-23.json`). Cross-brand model/hotkey contention not run; shared machine write lease remains unit/real-device WP0 covered. |
| J01–J08 | Real UI + DeepSeek/OpenCode joint acceptance | PARTIAL (multiple real passes) | 2026-12-23 real runs: (1) floating UI quick input → OpenCode/DeepSeek → Cua Notepad replace/read-back → result card; (2) V201 save-file ×3 with exact disk verification (`docs/v2/real-e2e-save3-2026-12-23.json`); (3) V206/V207 managed Playwright browser localhost form → real confirmation card approve → browser result read back → Notepad report exact file verified (`docs/v2/real-e2e-browser-2026-12-23.json`). Full J01–J08 scenario matrix (overlay annotations live, multi-monitor, etc.) not all run. |

## 2026-12-23 verification addendum

- Native glass live check: `glass-live-evidence.json` records OS build 26300,
  WebView2 159.0.4402.72, DWM backdrop attributes (3/2/1), `SetWindowRgn`
  behavior, and the documented fallback decision. `getComputedStyle`/snapshot
  `data-material` now reflects the actually applied material, not only the
  preference.
- Window regions from JS `collectShapes()` (`floating.js`) are sent with
  `resize_pill` and applied in Rust (`floating.rs::set_window_regions`) for exact
  shaped clipping/click-through; window region clipping was verified with
  `GetWindowRgn` returning the pill box [10,13,305,71] at 125% scale.
- Real smoke run confirms the floating result card appears for structured runs
  and no screenshot/capture frames are requested in structured mode.
- `build.rs` now emits `rerun-if-changed` for `ui/floating.html`,
  `ui/floating.css` and `ui/floating.js` so UI edits always rebuild the asset.

## Hostile / invalid fixture coverage

- Script-like annotation label drawn as plain text (Canvas `fillText`; no
  `innerHTML` anywhere in overlay/floating JS).
- Unknown `kind`/`style` normalized to `outline`/`accent` (Python + Rust lenient
  parsing tests).
- Oversized labels capped (120 producer / 240 session clamp / 160 overlay slice),
  control characters stripped.
- Huge/zero/negative rects rejected by producer (`annotation_upsert` refuses
  zero frame), Rust overlay validation, and session numeric bounds; stale
  generation or `seq <= clearedSeq` upserts dropped; invisible targets produce
  no overlay geometry; a model annotation can never create a confirmation.
