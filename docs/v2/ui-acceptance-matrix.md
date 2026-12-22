# V2-UI Ambient Glass & Live Overlay — acceptance matrix

Date: 2026-12-22
Environment: Windows 11 build 26300, interactive session 1, single display in
this session, Microsoft Edge headless used for fixture renders. Real-model
joint acceptance J01–J08 is blocked by missing OpenCode executable/DeepSeek
credential (see `r1-acceptance-matrix.md`).

| ID | Check | Status | Evidence / note |
|---|---|---|---|
| UI01 | Static small icon ↔ hidden | PARTIAL (fixture/unit) | Existing `interaction.rs` idle visibility + new glass icon styling; headless fixture `floating-icon-dark.png`; real click/hide/tray cycle not re-run. |
| UI02 | Click/shortcut opens input bar, typing, Esc, no home popup | PARTIAL | Existing quick window and `floating.js` input flow preserved; fixture `floating-bar-light.png`; real keyboard/IME/Esc run not re-performed. |
| UI03 | Acrylic/solid toggle, drag, light/dark, no white flash/black edge | PARTIAL | Pure material decision + unit tests (`glass.rs`), settings persistence test, fixture renders for light/dark/solid/tint; **native DWM material appearance on live window NOT verified in this round**. |
| UI04 | Inject feedback while user types in fixture: foreground/keyboard/cursor unchanged | PARTIAL | Prior WP0 D05 real-device background write left foreground HWND and cursor unchanged; new overlay is click-through/no-activate; real feedback injection during user typing not run. |
| UI05 | action started/result verified/unknown distinguishable | PASS (fixture + Rust unit) | `control_bridge.rs` translation test; headless overlay fixture `overlay-kinds-*.png` shows pointer/outline/highlight/arrow/labels; verified=success, failed=danger, unknown/unverified=warning. |
| UI06 | Burst of actions, clear then stale upsert not revived, idle loop stops | PASS (unit) / PARTIAL (browser timing) | Existing overlay generation/seq/clear gating kept; annotation cap 16 + eviction; expiry deletes; no rAF when empty by existing loop. Rust/Python tests cover clear/seq; browser burst performance not measured. |
| UI07 | Entity move/close/occlude/expire/scope revoke updates or clears | PARTIAL | Python `annotate` follow updates/removals + scope reset events tested; overlay `action.started` invisible target no geometry; real moving window UI E2E not run. |
| UI08 | Dual monitor mixed DPI 100/125/150%, negative coords, hotplug | BLOCKED / NOT RUN | Only one display in this session; existing path-2 global physical pixel math and overlay positioning preserved; mixed-DPI multi-monitor not tested. |
| UI09 | Risk confirmation card timeout/decline/approve revision change | PARTIAL | Existing independent `confirm.html` untouched (not reworked); annotations/tools cannot open/approve it; stale confirm handled by controller revision checks; real card run not re-performed. |
| UI10 | Stop/Esc×2/takeover/disconnect; overlay clears; old task gone | PARTIAL | Bridge sends generation clear on runtime stopped/failure; controller stop fences writes; real UI Stop/Esc run not performed in this round. |
| UI11 | quiet/default/guided modes; fullscreen/focus reduces prompts; Stop/confirm always reachable | PARTIAL | `feedback_mode` persisted/tested; quiet filters action overlay in main; guided/collaborative pass annotations; automatic fullscreen/focus detection not implemented (manual/setting only); Stop/confirm never filtered. |
| UI12 | reduced-motion, high contrast, keyboard, screen reader | PARTIAL | `data-reduced-motion`, `prefers-reduced-motion`, `forced-colors`, `focus-visible`, keyboard handlers preserved; material falls back under high contrast; screen reader not tested. |
| UI13 | Offline start, no CDN/Node resident, no leftover windows | PARTIAL | Assets are `include_str!` composed into one document (glass.css registered in build.rs); Rust unit tests + cargo build; no app launch/packaging verification this round. |
| UI14 | Two brands in parallel: icon/settings/hotkey/tray/task ownership independent, cross-brand events refused | PARTIAL | Brand identities unchanged; shared machine write lease from WP0 D11; real two-brand GUI not run. |
| J01–J08 | Real UI + DeepSeek/OpenCode joint acceptance | BLOCKED | No OpenCode executable / DeepSeek credential in this environment; no mock substituted as pass. |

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
