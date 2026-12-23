# V2-UI Ambient Glass & Live Overlay — development report

Date: 2026-12-22
Branch: `feat/v2-r1-runtime` (Aivela; shared client code to be synced to Freefall Windows)
Baseline: Aivela `30f1389`, Freefall `0f8dd5d` (dev)
Scope delivered: U1 native material adapter, U2 glass tokens/presentation
settings/floating states, U3 action feedback (virtual pointer, outline,
labels) and U4 entity-bound annotations/arrow/highlight/text/region with
follow + safety clear, plus the trusted presentation bridge from R1 and
fixture screenshots. Native DWM appearance on a live desktop still requires a
manual/real-desktop check (see acceptance matrix).

## Reused components (no UI rewrite)

- Existing Tao 0.38 / Wry 0.58 / WebView2 shell, transparent no-redirection
  window path, capture exclusion (`WDA_EXCLUDEFROMCAPTURE`), click-through
  overlay styles and `window.__overlay` path-1/path-2 protocol were kept.
- Existing `presentation_settings.rs`, `settings.rs`, `floating.rs`,
  `control_bridge.rs`, `session.rs`, `main.rs`, `overlay.rs`, `floating.*` and
  `settings.js`/`i18n.js` were extended, not replaced.
- No Node runtime, React, Electron, Tauri-sidecar, CDN or full-screen
  screenshot/material loop was added.

## Implemented

### U1 — native material adapter (`src/glass.rs`)

- `GlassMaterial {Auto, Acrylic, Mica, Tint, Solid}`, `SurfaceKind` and
  `GlassKind`.
- Pure decision `choose_material(preference, surface, os_build,
  system_transparency, high_contrast)`:
  - overlay ⇒ `None` always (never blur the full-screen annotation canvas);
  - high contrast or Windows transparency disabled ⇒ readable `Tint`/`Solid`;
  - Win11 22H2+ (build ≥ 22621): `DWMWA_SYSTEMBACKDROP_TYPE` Mica for the
    opaque Settings surface; Acrylic falls back to legacy accent on older builds
    and to Tint if both fail;
  - Windows 10: legacy acrylic accent policy (`SetWindowCompositionAttribute`)
    for Settings; Mica downgrades to Tint; failures never panic;
  - **2026-12-23 real-device update:** on Windows 11 26300/WebView2 159, DWM
    backdrop (acrylic/mica) and legacy accent both paint the entire padded HWND
    rectangle and ignore `SetWindowRgn`, turning the transparent pill padding
    into a fog slab. Per the V2-UI guide ("无法保证圆角与非可见部分透明时，回退前景
    tint"), floating surfaces now always choose readable foreground `tint`
    (or `solid`), while Settings keeps native Mica/Acrylic policy. Window regions
    are still clipped to the visible shapes via `SetWindowRgn`. Evidence:
    `docs/v2/glass-live-evidence.json`, `docs/v2/screenshots/glass-live-*.png`.
- `configure_material(window, surface, preference)` uses only the pinned
  `windows` crate (no new dependency). Applied at window creation and on
  settings/material/theme changes via `Floating::apply_material`, never per
  frame. The quick input window gets the same adapter on lazy creation.
- System transparency (`EnableTransparency`) and high contrast
  (`SPI_GETHIGHCONTRAST`) are queried; the CSS `data-material` from the
  snapshot matches the chosen readable material.
- `ui/glass.css` holds original tokens/fallbacks for
  acrylic/mica/tint/solid × light/dark, `prefers-reduced-motion`,
  `data-reduced-motion="1"` and `forced-colors`.

### U2 — ambient presentation and settings

- `PresentationSettings` adds `material` and `feedback_mode`; `Settings` stores
  them (`auto`/`collaborative` defaults, unknown values normalize to defaults),
  `settings_for_ui` exposes them to the floating snapshot and settings window.
- `floating_snapshot` includes `material` (CSS-effective) and `feedback_mode`;
  `floating.js` applies `data-material`, `data-feedback-mode`,
  `data-reduced-motion`, `data-theme`.
- Settings window General pane has “Window material” and “Action feedback”
  selects (en/zh i18n); saved through the existing `save_settings` IPC path.
- Icon tile is visually ~38 DIP in the existing 44 DIP hit target, with a
  material ring, no permanent badge/glow animation; existing hidden/icon/bar/
  tray entry semantics remain in `interaction.rs`.

### U3/U4 — action feedback and entity annotations

- `overlay.html` path 2 extended with `kind`: `outline` (default), `highlight`,
  `pointer`, `arrow`, `text`, `region`; bounded `style` colors
  (`accent`/`info`/`success`/`warning`/`danger`).
- Virtual AI pointer is drawn on the Canvas (sail/arrow glyph, pulse,
  180 ms ease-out from the previous target, short fade when far/cross-screen);
  it never calls `SetCursorPos`/`SendInput` or changes the real cursor.
- Labels use Canvas `fillText` only (never `innerHTML`): two-line wrap, width
  clamp to viewport, prefer above target else below, bounded text. Hostile
  `<script>` text is drawn as plain text.
- Existing generation/seq/clear gating is preserved; expired annotations are
  deleted; global cap 16 annotations (oldest evicted), producer caps 8/task.
- `overlay.rs` adds a lenient closed `kind` field (`outline` fallback) to
  `Annotation` and the wire command; existing validation, label cap and inline
  script escaping remain.
- `control_bridge.rs` translates trusted `watch` presentation events
  (`action.started`, `action.result`, `annotation.*`, `scope.reset`) into
  bounded overlay commands (`presentation_overlay_command`), sends them via
  new `UiCommand::PublishPresentation`; `action.started` becomes a pointer
  only for visible targets (occluded/offscreen ⇒ no geometry, task pill only);
  `verified` is success, `failed` danger, `unknown`/`unverified` warning;
  invisible result removes the started pointer. On runtime failure/disconnect
  the bridge clears the lost generation (`seq u64::MAX`). The session worker
  re-validates id/rect/label/kind/style/ttl before emitting `SessionEvent::Overlay`.
- `feedback_mode = quiet` filters action-category overlay feedback in `main.rs`;
  confirmation/Stop/task status are never filtered. `guided`/`collaborative`
  show action feedback and annotations.
- Entity annotations come from R1 `desktop_annotate` (bounded tool schema in
  `docs/v2/v2-mcp-tools.json`); gateway follow logic updates/removes them from
  fresh observations. A `needs_confirmation` event or any annotation can never
  open/approve the trusted confirmation card.

## Verification

- Rust unit tests: `cargo test -p freefall-app` — 130 passed, 0 failed,
  1 ignored (includes new `glass` decision/fallback tests, overlay kind
  round-trip/script-fallback test, control-bridge presentation translation
  test, settings material/feedback persistence test, composed HTML/asset
  checks). Build/workspace test results are recorded in
  `docs/v2/r1-evidence.jsonl`.
- Python: presentation events and fixtures covered by
  `tests/test_computer_use_r1_v2.py` and `tests/test_presentation_contract_v2.py`.
- Fixture screenshots (`docs/v2/screenshots/`, manifest
  `docs/v2/ui-fixture-manifest.json`) rendered the real UI HTML/CSS/JS assets
  with headless Microsoft Edge over a synthetic desktop backdrop:
  floating bar (light), icon (dark, solid fallback), running task pill,
  result card (dark tint), and overlay with arrow + warning label, highlight,
  virtual pointer + label, and verified outline in light/dark themes.
- 2026-12-23 real-device update: native DWM/legacy blur was probed on the
  running app and rejected for padded floating windows (whole-window fog), with
  the documented tint/solid fallback verified live at 125% scale and snapshot
  `data-material` now reporting the actually applied kind (`effective_css`).
  Real joint smoke also confirms the floating result card for structured runs.
- 2026-12-23 (later): fullscreen auto-quiet — Settings → General adds
  `auto_quiet_fullscreen` (default on, stored and applied without brain restart);
  Rust detects when another process's foreground window covers its whole monitor
  (`covers_monitor` + `foreground_fullscreen_other`) and suppresses ordinary
  action-category overlays while keeping confirmations/Stop visible. Pure
  geometry/persistence tests pass; Windows focus assist is not detected and a
  live fullscreen task probe was not run.
- 2026-12-23 (latest): `SHQueryUserNotificationState` detection covers presentation/Focus Assist/quiet hours in addition to foreground fullscreen; floating aria-labels now re-translate on every render (fixed stale OS-language aria label caught by the AX-tree check); `ui_snapshot.py` passes 13/13 baselines plus accessibility-tree and auto-quiet switch checks; real Stop button and Esc×2 runs pass; two-brand concurrent GUI smoke passes.
- Not yet verified: mixed-DPI multi-monitor, external NVDA/Narrator screen reader, live fullscreen/Focus-Assist task probe, live drag re-test (see `docs/v2/ui-acceptance-matrix.md`).

## Rollback

- Material is a presentation setting (`material`: `auto`/`acrylic`/`mica`/
  `tint`/`solid`); setting `solid`/`tint` (or disabling Windows transparency)
  disables native blur without touching Stop/confirm/task control.
- `feedback_mode = quiet` suppresses action overlay feedback; failing overlay
  rendering does not block actions (events are best-effort UI projections).
- UI code is independent of `FREEFALL_COMPUTER_USE=structured`; legacy runtime
  keeps working with the new shell.
