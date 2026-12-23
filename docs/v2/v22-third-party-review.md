# V2.2 third-party reuse review

Date: 2026-12-23

No third-party source files were copied or vendored in this round. Existing
implementations were reused: Tao/Wry/WebView2 shell, `client_use` protocol,
OpenCode 1.19.6, DeepSeek API, Cua Driver 0.82.1, Playwright 1.56.0 (optional
browser extra), and the existing overlay Canvas primitives.

## References reviewed / checked

| Candidate | Use in guide | Outcome |
|---|---|---|
| `tauri-apps/window-vibrancy` | native acrylic/mica POC for floating windows | **Not vendored.** Existing native glass probe (`docs/v2/glass-live-evidence.json`) already showed Windows 11 26300 DWM system backdrop and legacy accent paint the whole padded HWND despite `SetWindowRgn`; window-vibrancy would face the same compositor path for a transparent padded WebView2 window. Kept the readable CSS tint/solid fallback and window-region clipping. No files copied. |
| `dpawlikowski/liquid-glass`, `rdev/liquid-glass-react` | edge highlight / elastic transition inspiration | **Not vendored.** Existing `ui/glass.css` tokens and CSS motion provide the restrained tint/edge/highlight layer; no React or new framework added. No files copied. |
| `unn-Known1/clickyX` | virtual pointer / bubbles | **Not vendored.** Existing `ui/overlay.html` already implements the non-moving virtual pointer, rounded labels, pulse and fade; V2.2 kept it and added no external runtime. No files copied. |
| `ProAnima/Sketchover` | drawing geometry / arrow / region primitives | **Not vendored.** Existing Canvas outline/highlight/pointer/arrow/text/region primitives and bounded validation cover the current structured fixtures; no whiteboard or media features imported. No files copied. |

Because no external source was adopted, no fixed upstream SHA or license text
needs to be shipped for these candidates. Existing third-party notices remain in
`THIRD_PARTY_NOTICES.md`.
