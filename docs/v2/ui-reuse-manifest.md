# V2-UI third-party reuse and provenance manifest

Date: 2026-12-22

The V2-UI guide asked to reuse selected open-source components where they fit
and to record exact provenance for any copied source. This round copied **no
third-party source files or assets** into the repository. The native material
adapter calls Windows DWM / user32 APIs directly through the already-pinned
`windows = 0.62.2` crate (existing dependency; only two Win32 feature flags
were enabled in the same crate: `Win32_System_SystemInformation` and
`Win32_UI_Accessibility`). The visual layer, virtual pointer, annotation
primitives and fixture renderer are original code in this repository.

| Candidate (guide) | License | Decision this round | Reason / what is used |
|---|---|---|---|
| `tauri-apps/window-vibrancy` | MIT / Apache-2.0 | Not added as a dependency | Offline build and full D: drive (0 bytes free) made adding/fetching a new crate unsafe; the two Win32 calls needed (DWM `DWMWA_SYSTEMBACKDROP_TYPE`, legacy `SetWindowCompositionAttribute`) are small and are implemented in `src/glass.rs` with fallback logic and unit tests. Avoids duplicate material application and new Cargo.lock churn. |
| `dpawlikowski/liquid-glass` | MIT | Reference only (no files copied) | Original CSS tokens/selectors written in `ui/glass.css` (edge glint, tint layers, material/theme/reduced-motion/forced-colors variants). Scene mirroring/turbulence deliberately omitted for small floating surfaces. |
| `unn-Known1/clickyX` | MIT | Reference only (no files copied) | No repository clone or copy performed. Virtual AI pointer, eased motion (180 ms ease-out, short fade when target moves far), pointer pulse, label placement/clamping and multi-line Canvas label were implemented originally in `ui/overlay.html`. No Codex sidecar/screen capture/STT/LLM/scheduler was introduced. |
| `ProAnima/Sketchover` | Apache-2.0 | Reference only (no files copied) | Arrow/arrowhead, outline, highlight, region and TTL fade are original Canvas primitives in `ui/overlay.html`. No whiteboard/recording/telemetry/auto-update code was added. |
| `microsoft/PowerToys` MouseHighlighter | MIT | Not needed | WebView overlay draw path stayed performant; no native highlighter hook added. |
| `rdev/liquid-glass-react` | MIT | Not used | React not introduced; original CSS only. |

## Local provenance of UI changes

| Local file | Origin | Notes |
|---|---|---|
| `clients/windows-app/src/glass.rs` | Original (this repo) | Native DWM backdrop + legacy acrylic accent + registry/accessibility queries via existing `windows` crate; pure `choose_material` decision tests. |
| `clients/windows-app/ui/glass.css` | Original (this repo) | Glass tokens and material/theme/fallback/accessibility rules. |
| `clients/windows-app/ui/overlay.html` | Existing file extended | Added bounded kinds (`outline`, `highlight`, `pointer`, `arrow`, `text`, `region`), virtual pointer, two-line Canvas label wrapping, max 16 annotations, reduced-motion handling; preserved path 1 and path 2 generation/seq semantics and `window.__overlay` API. |
| `clients/windows-app/src/overlay.rs` | Existing file extended | Added lenient closed `kind` field to `Annotation` and its wire command; existing validation/escaping unchanged. |
| `clients/windows-app/ui/floating.css`, `ui/floating.js` | Existing files extended | `data-material`, `data-feedback-mode`, `data-reduced-motion` attributes and glass surface overrides; existing layout/markup preserved. |
| `clients/windows-app/ui/js/settings.js`, `ui/js/i18n.js` | Existing files extended | Material + action-feedback settings (en/zh). |
| `clients/windows-app/src/control_bridge.rs`, `session.rs`, `main.rs` | Existing files extended | Trusted presentation watch → bounded overlay command translation, `PublishPresentation`, quiet-mode action filter, material apply on settings change. |
| `scripts/acceptance/ui_fixture_render.py` | Original (this repo) | Headless Edge fixture screenshots of the real UI assets over a synthetic backdrop; not part of the product app. |

## Brand assets

Aivela continues to use the approved sail/A icon assets already in the repo
(`assets/` and `clients/windows-app/assets/`, produced by
`scripts/build_brand_icons.py`). No external brand/icon/asset was copied. The
icon tile in the floating shell uses the existing inline `#sail` symbol with a
subtle material ring and no permanent “AI” badge; no logo shape was changed.
