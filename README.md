# Freefall for Windows — the real-time desktop agent

[English](README.md) | [简体中文](README.zh-CN.md)

<p align="center">
  <img src="assets/windows/onboarding.png" alt="Freefall for Windows onboarding" width="300">
  &nbsp;&nbsp;
  <img src="assets/windows/home.png" alt="Freefall for Windows main window" width="300">
</p>

> An open-source Windows Computer Use Agent project: Aivie understands your workspace, reads content, and takes action across supported apps — talk or type, with any model (OpenAI, Anthropic, Gemini, OpenRouter, DeepSeek, local Ollama, or the offline Demo). Freefall for Windows is a **source preview**; there is no signed installer download.

This repository builds on [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall) (MIT), whose Windows side shipped as a **terminal preview**. Freefall for Windows keeps the upstream Freefall name for open-source visibility and keeps the upstream Rust client core, Windows backends and safety design intact. It adds a native Windows desktop app (tray + WebView2 UI, push-to-talk, Live voice, background execution, confirmation card and overlay) and carries the shared structured computer-use runtime and tests.

**Two brands, one product category.** Freefall for Windows is the open-source project; **Aivela** is the independent long-term brand, and **Aivie** is the assistant name. Both are an advanced Computer Use Agent. Freefall for Windows is not affiliated with, sponsored by, or endorsed by OpenAI or by the upstream Freefall maintainers. Per-claim evidence and allowed wording are tracked in [docs/website-claims.md](docs/website-claims.md).

- License: MIT (see [LICENSE](LICENSE))
- Upstream project: <https://github.com/walidboulanouar/freefall>
- This fork: <https://github.com/jihanuo/freefall-windows>
- Website: <https://jihanuo.github.io/freefall-windows/>
- Website claims and evidence: [docs/website-claims.md](docs/website-claims.md)
- Contributing: [CONTRIBUTING.md](CONTRIBUTING.md)
- Upstream original README: [README.upstream.md](README.upstream.md)
- 中文文档：[README.zh-CN.md](README.zh-CN.md)

---

## Status

The website and this README share the same status table.

| State | Items |
|---|---|
| Source preview | Application, build scripts and docs are public; no signed Windows installer is published. There is no download button. |
| Shared runtime | `src/freefall/computer_use/` and its targeted tests are synced into this repository (structured computer-use runtime + tests; 43 tests passed in the 2026-12-23 checkout). Real-device structured evidence in `docs/v2` was recorded through the shared/Aivela production hook and is labeled as such. |
| Freefall desktop UI | Tray + WebView2 dashboard, confirmation card, click-through overlay, and the V1.2 floating shell (icon, capsule, quick input) in source. It is its own Windows shell, not the full Aivela v2 ambient UI (no glass material adapter or Aivela v2 feedback-mode/auto-quiet settings). |
| Deferred | Real-model steering and pause/resume E2E, Freefall UI integration with the structured runtime, multi-monitor mixed DPI, external screen readers, live Focus Assist/fullscreen, cross-brand contention, Authenticode signing and release artifacts. |

---

## Screenshots

The interface is a light-first teal-to-sky-blue desktop design with an optional dark theme, shaped as an **agent assistant dashboard**:

- **Assistant** — a command bar with hold-to-talk, model/mode/target controls, the current task card with its step timeline, a prominent answer card and a compact activity feed.
- **History** — past tasks in a collapsible list.
- **Settings** — an in-app page with Model & keys / Voice / Behavior tabs.

| Assistant (dry-run task) | Onboarding (three steps) |
|---|---|
| ![Home](assets/windows/home.png) | ![Onboarding](assets/windows/onboarding.png) |

| History | Settings |
|---|---|
| ![History](assets/windows/history.png) | ![Settings](assets/windows/settings.png) |

| Confirmation card | Dark theme |
|---|---|
| ![Confirm](assets/windows/confirm.png) | ![Dark theme](assets/windows/dark.png) |

> There is also a full-screen transparent overlay that draws the companion pointer and annotations (`point`, `circle`, `arrow`, `highlight`, `ink.draw`) on your screen — see below. The V1.2 floating shell (icon, capsule, quick input) is in source as well; the full Aivela v2 ambient glass UI is not part of this repository's desktop app yet.

---

## Structured understanding (shared runtime)

Aivie works with text, controls, and page information exposed by supported applications. When structured information is sufficient, it can understand and act without repeatedly taking screenshots. Custom-drawn controls, image-only content and unsupported apps may still need screenshots or may not be available.

What is in this repository today:

- `src/freefall/computer_use/` — the shared, brand-free structured computer-use runtime: frozen contracts, desktop registry and entity snapshots, gateway with machine write lease, read-back verification and write-ahead journal, Cua driver (`drivers/cua.py`), managed Playwright browser adapter (`drivers/browser.py`), refresh coordinator and presentation events.
- `tests/test_computer_use_v2.py`, `tests/test_computer_use_r1_v2.py`, `tests/test_presentation_contract_v2.py`, `tests/test_browser_adapter_v2.py`, `tests/test_window_dirty_event.py` — mock/unit coverage (43 tests passed in the current checkout).
- `docs/v2/` — acceptance matrices, development reports, driver contract and real-device evidence from the shared runtime.

What is **not** claimed for this repository:

- The Freefall desktop app is not the full Aivela v2 ambient UI. The Aivela-specific production wiring (`aivela.integration.*`, including task control, MCP and OpenCode integration) lives in Aivela and is not in this repository. The Freefall desktop app does not yet expose the structured runtime end-to-end.
- The real-device runs in `docs/v2` were executed with `aivela.exe` through the shared/Aivela production hook. They are shared-runtime evidence, not Freefall desktop UI evidence; read the labels in `docs/v2/r1-acceptance-matrix.md`, `docs/v2/v2-acceptance-matrix.md` and `docs/v2/ui-acceptance-matrix.md` before quoting them.
- Structured mode in the shared/Aivela runtime is opt-in (`FREEFALL_COMPUTER_USE=structured`). The public Freefall desktop app continues to use the upstream client/session path and does not wire this mode yet.

---

## What the Windows UI version adds

Upstream's Windows preview is a terminal client only. This fork adds a new crate, `clients/windows-app`, which builds `freefall.exe` — a desktop app (source preview) with:

| Capability | Upstream Windows preview | Freefall desktop app (source preview) |
|---|---|---|
| Interface | Terminal CLI | Native tray + WebView2 desktop app: slim icon rail, assistant dashboard, History and Settings views, three-step onboarding, light/dark themes |
| Models & keys | Environment variables | Graphical provider/model picker; keys stored in Windows Credential Manager (never written to disk) |
| Voice input | No client audio | Global push-to-talk (default `Ctrl+Alt+Space`) + WASAPI microphone capture streaming audio frames |
| Voice output | None | Live mode `voice_out` playback + SAPI spoken `say` replies |
| Confirmation UX | Headless: denies everything | Always-on-top countdown confirmation card; only an explicit user click approves; timeout denies |
| Privacy consent | Terminal Enter prompt | Graphical consent dialog; stored in `~/.freefall/client-consent.json` |
| Drive mode | Refused (no consent flow) | Available after an explicit consent dialog (real mouse and keyboard) |
| On-screen drawing | None | Transparent click-through overlay: companion pointer, circle, arrow, highlight, `ink.draw` |
| System integration | None | Tray menu, single instance, launch at login, always-on-top, app icon |
| Target app binding | `--private APP` by hand | App dropdown listing visible windows automatically |
| Acting inside apps | Supported | Reuses the existing UI Automation / SendInput / low-level hook backends unchanged |
| Safety gate / Private mode / password-field protection | Supported | Fully inherited, no policy relaxed |

---

## Features

### Desktop UI

- **Agent-assistant desktop layout (860×660, resizable, light-first teal/sky-blue, optional dark theme)**: borderless rounded-corner window with a custom title bar, a slim icon rail (Assistant / History / Settings + theme toggle) and a centered content canvas. It is deliberately an assistant dashboard rather than a chat window: there are no chat bubbles or conversation threads.
- **V1.2 floating shell (source)**: a separate frameless window with icon, capsule and quick-panel states (`ui/floating.html`, `ui/floating.css`, `ui/floating.js`, `floating.rs`, `interaction.rs`, `placement.rs`, `presentation_settings.rs`). Idle visibility, remembered placement, theme, reduced motion and screen-feedback visibility are supported. This is the V1.2 shell, not the full Aivela v2 ambient glass UI (glass material adapter, feedback modes and auto-quiet settings are Aivela-side).
- **Assistant dashboard**: a hero card with the Freefall avatar, live status, a large command bar (input, hold-to-talk mic button, hotkey chip, send), quick suggestion chips, a mode segmented control (Dry-run / Background / Drive / Guide), the target-app picker and a mode hint. Below it sit the current-task card (title, state badge, brain notes, step timeline with ✓/✕/pending marks and error text), a prominent **Freefall says** answer card, a Live transcript card, a compact Activity feed (recent prompts, system notes, errors and logs) and a footer line with the disclosure text and `brain verified` badge.
- **History view**: past tasks in a collapsible list with state badges and their notes; the newest task is expanded by default.
- **Settings page**: an in-app two-pane settings screen with **Model & keys**, **Voice** and **Behavior** tabs — provider/model, Credential Manager keys (save or remove), speech-to-text (Off / OpenAI / Deepgram / Fake for testing), speech language, talk shortcut, launch at login, always-on-top, global Drive consent, spoken replies, Live speech and on-screen drawing. Changes are saved with one button and the brain restarts when needed.
- **Three-step onboarding**: a split layout with a gradient hero panel on the left and a clean card on the right:
  1. What Freefall is and what it can access ("An agent, not another chat");
  2. Pick a model (OpenRouter / OpenAI / Anthropic / Gemini / DeepSeek / Local Ollama / offline Demo), enter model name and API key; the key goes to Windows Credential Manager;
  3. Privacy disclosure and acknowledgement, then the main workspace.
- **Target app picker**: enumerates visible top-level windows (one entry per process, shell windows skipped), so you can share the full screen or one app only (Private mode).
- **Header status**: `Waiting for you` / `Listening…` / `Working…` / `Live` / error states, plus `brain verified` in the footer when the owner-token handshake succeeds.
- **Light and dark themes**: one click on the rail toggles between the fresh light palette and a dark navy palette; the choice is remembered locally.
- **State-driven frontend**: Rust keeps a single source of truth and pushes full snapshots to WebView2. The UI uses plain HTML/CSS/JS — no framework, no bundler, fully offline.

### Push-to-talk voice

- Default global shortcut **Ctrl+Alt+Space** (configurable in Settings to `ctrl+shift+space`, `alt+shift+space`, `shift+f9`, etc.). This default avoids `Ctrl+Space` (input-method switch on Chinese Windows), `Ctrl+Shift` (keyboard-layout switch), and `Alt+Space` (window menu).
- Uses a `WH_KEYBOARD_LL` low-level keyboard hook and **never swallows input** (always calls `CallNextHookEx`).
- While held, captures the default microphone through cpal / WASAPI, resamples to **24 kHz mono PCM16**, and streams 20 ms (480-sample) chunks as `AudioIn` binary media frames. On release it sends `input.audio.end` with the pointer position at release time, so spoken instant commands like "click" land where you point.
- The microphone button in the UI works the same way (hold to talk).
- If no microphone is available, the button is disabled and a clear message is shown.

### Live voice mode

- Clicking `Live` streams the microphone continuously with `live.start` (optional spoken replies), plays `voice_out` PCM16 24 kHz audio chunks from the brain through cpal, and renders `live.state` / `live.transcript` / `live.activity` updates.
- Clicking again, pressing Stop, or pressing Esc twice sends `live.stop` and silences audio.

### Spoken replies (TTS)

- `say` replies are read aloud asynchronously by the built-in Windows voice (SAPI `SpVoice`, on a dedicated COM thread) when "Speak replies aloud" is enabled. Stop / Esc / a new request interrupts immediately.
- No network or key needed — the counterpart of the macOS app's on-device `AVSpeechSynthesizer`.

### Modes and safety interactions

- **Dry-run**: plans every step and shows what it would do; nothing is clicked or typed (default).
- **Background**: acts only inside the target app without moving the pointer; requires picking a target app.
- **Drive**: uses the real mouse and keyboard. Enabling it first shows a consent dialog explaining the impact; only then is `drive_consent: true` sent in `session.create`.
- **Guide**: explains, points and draws; never acts.
- The scripted Demo model is restricted to Dry-run / Guide.
- **Confirmation card**: a brain `confirm.request` opens an always-on-top floating card (480×176, countdown, summary, Cancel / Approve Now) and a fallback banner in the main window. **Only an explicit user click approves**; the countdown expiring denies and closes the card. A confirmation never approves itself and cannot be answered by keys typed before it appeared.
- **Consent dialog**: before the first request to a new hosted service (planner / safety check / STT), a dialog lists the recipients. Accepted sets persist in `~/.freefall/client-consent.json`, shared with the upstream CLI format.
- **Esc twice stops everything**: reuses the upstream low-level keyboard/mouse hooks polled by the session thread. Stopping releases held keys/buttons, clears confirmation cards, and stops Live/TTS. The Stop button sends the same `computer.input.nack(scope=escape)` as Esc twice.
- Password-field protection, fail-closed Private mode, the capture border, and privacy masking all come unchanged from the upstream core and Windows backends.

### On-screen overlay and drawing

- A separate full-screen transparent WebView2 window (`WS_EX_LAYERED` transparency, mouse click-through, non-focusable, hidden from the taskbar), positioned over the primary monitor's physical pixels and excluded from captures via `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` so it never pollutes frames sent to the model.
- Two sources of drawings:
  - Brain `ink.draw` events (`circle`, `rect`, `arrow`, `line`, `text`, `clear`);
  - v1 command lines sent to clients without the `draw` capability: `point X Y "label"`, `circle X Y R`, `arrow X1 Y1 X2 Y2`, `highlight X Y W H`, `clear`.
- Frame-pixel coordinates are converted with the newest capture mapping (`latest_mapping`: region + frame size) into global physical pixels and then into overlay CSS pixels using its device pixel ratio.
- The companion pointer has a pulsing halo and label bubble; all shapes fade out on TTL and are cleared immediately by `clear`; the overlay window hides itself when empty.

### System integration and brain lifecycle

- **Tray icon**: implemented directly with `Shell_NotifyIcon` (no extra deps). Left click shows the window; right-click menu: Open / Stop / Quit. The icon is generated from the project logo (multi-size `.ico`).
- **Single instance**: named mutex `Local\FreefallAppWindows`. A second launch posts a message to the running instance to show its window and exits.
- **Launch at login**: writes `"freefall.exe" --minimized` to `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`.
- **Brain management**: on startup the app starts its own Python brain in the background:
  - Interpreter lookup: `FREEFALL_PYTHON` → installed `brain\python\python.exe` → `.venv\Scripts\python.exe` walking up from the executable or the current folder;
  - Port selection: if `8765` is held by another program, tries the next 10 ports;
  - Starts the brain with a fresh 32-byte owner token and verifies the HMAC-SHA256 nonce handshake (`brain verified`). Owner status is required for Drive consent, confirmations and Live;
  - Injects only the API keys saved in Credential Manager that the current configuration needs (removing inherited `*_API_KEY` variables), and passes `FREEFALL_EXIT_WITH_APP=1`, `--only-named-hosted`, `--decider local`, `--app-provider`, `--stt`, and related flags;
  - Stops the brain on exit. `FREEFALL_BRAIN_URL` connects to an externally started brain (for development/testing; shown as `brain not verified`).

---

## Quick start

### Option 1: Build the portable folder (recommended for local use)

Prerequisites: Windows 10/11 x64, WebView2 Runtime (included in Windows 11; usually present with Edge on Windows 10), a Rust toolchain (see Development), and a Python 3.11+ brain (the repository `.venv` works).

```powershell
# From the repository root
powershell -ExecutionPolicy Bypass -File clients\windows-app\packaging\build-portable.ps1
```

This creates `clients\windows-app\packaging\out\Freefall-win-x64\` containing:

```
freefall.exe            Desktop app (tray / WebView2 UI / voice / overlay)
freefall-windows.exe    Terminal client (upstream preview)
WebView2Loader.dll      WebView2 loader (must sit next to freefall.exe)
freefall.ico            Tray and window icon
Run-Freefall.cmd        Launcher
README.txt
```

Double-click `Run-Freefall.cmd`. In a source checkout it automatically finds the repository's `.venv\Scripts\python.exe`; otherwise set `FREEFALL_PYTHON` to a Python with Freefall installed, or set `FREEFALL_BRAIN_URL` to a brain started by hand.

### Option 2: Build the MSI installer

The MSI installs the desktop app, terminal client and brain (python.org's signed embeddable Python with hash-locked dependencies) into `Program Files\Freefall`, adds `bin\` to PATH, and creates a **Freefall** Start menu shortcut pointing at `bin\freefall.exe`. It needs PowerShell 7, the .NET SDK (for WiX 5), a host Python of the same minor version (3.13), and network access:

```powershell
pwsh clients/windows/packaging/build-msi.ps1 -HostPython python
```

The installer is written to `clients/windows/packaging/out/Freefall-<version>-x64.msi`. CI (the `msi` job in `.github/workflows/ci.yml`) builds, silently installs, checks and uninstalls it. `check-msi.ps1` and `scripts/ci/check_msi.py` were updated to verify `bin\freefall.exe`, `WebView2Loader.dll`, `freefall.ico` and the new Start menu target.

### Option 3: Run from source

```powershell
# Prepare the brain (repository root; every dependency is pinned)
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"

# Run the desktop app (debug builds keep the console for logs)
cargo run --manifest-path clients\Cargo.toml -p freefall-app

# Unit tests / lint
cargo test --manifest-path clients\Cargo.toml -p freefall-app
cargo clippy --locked --manifest-path clients\Cargo.toml -p freefall-app -p freefall-client-core -p freefall-protocol -p freefall-windows --all-targets -- -D warnings
```

The first launch opens onboarding. Without an API key, pick **Demo** (`fake:demo`, a scripted offline model that needs no key or network) to try the whole flow.

---

## Usage

### Basic flow

1. Onboarding: pick a model (or Demo) → accept the disclosure → main screen.
2. Type a request in the input box (for example `scroll down`) and press Enter, or hold `Ctrl+Alt+Space` and speak (needs a speech-to-text provider and its key configured in Settings).
3. Pick a **Mode**: Dry-run (default) / Background (pick a target app first) / Drive (consent required) / Guide.
4. The task card shows planned steps, each command result, and the `say` reply.
5. Risky actions open the always-on-top confirmation card; no answer within the countdown (30/60 s) is a denial.
6. Click **■ Stop** or press **Esc** twice at any time to stop and release every held key.
7. Closing the main window keeps Freefall in the tray; use the tray menu to reopen or quit.

### Environment variables (development / testing)

| Variable | Effect |
|---|---|
| `FREEFALL_PYTHON` | Python interpreter used for the brain |
| `FREEFALL_BRAIN_URL` | Connect to an already running brain (e.g. `ws://127.0.0.1:8799/v1/session`) instead of starting one |
| `FREEFALL_OVERLAY_CAPTURABLE` | Keep the overlay visible to screen captures (debugging only) |

### Where data lives

| Item | Location |
|---|---|
| Non-secret settings | `%APPDATA%\Freefall\settings.json` |
| API keys | Windows Credential Manager under `Freefall:<ENV_NAME>` (e.g. `Freefall:OPENAI_API_KEY`) |
| Hosted-service consent | `%USERPROFILE%\.freefall\client-consent.json` |
| Launch at login | `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, value `Freefall` |

---

## Architecture

```mermaid
flowchart LR
    subgraph UI["freefall.exe (Rust)"]
        W["WebView2 main window<br/>onboarding / settings / tasks / history"]
        C["Confirmation card<br/>+ countdown"]
        O["Transparent overlay<br/>companion pointer / drawings"]
        T["Tray + single instance"]
        H["Global PTT hook"]
        A["WASAPI mic / audio playback / SAPI TTS"]
        S["Session worker thread<br/>Client + Windows backends"]
    end
    B["Python brain (serve)<br/>planning / safety gate / STT / Live"]
    M["Model providers / local models"]
    W <-->|IPC + evaluate_script| UI
    W --> S
    C --> S
    S --> O
    H --> A --> S
    S <-->|loopback WebSocket + media frames| B
    B <--> M
```

### Code layout

```
clients/windows-app/              New: Windows desktop app crate (bin: freefall)
  src/main.rs                     UI event loop, windows/webviews/tray/hotkey/session wiring,
                                  IPC handling, settings application
  src/session.rs                  Session worker: core Client + Windows backends, capture cadence,
                                  confirmations, audio frames, draw parsing, app list
  src/audio.rs                    cpal WASAPI microphone capture and voice_out playback (resampling)
  src/hotkey.rs                   Global PTT low-level keyboard hook (WH_KEYBOARD_LL)
  src/tray.rs                     Tray icon, menu, hidden message window, single-instance mutex
  src/tts.rs                      SAPI SpVoice spoken replies
  src/brain.rs                    Brain launcher: interpreter lookup, owner token, keys, port fallback
  src/settings.rs                 settings.json, provider catalog, Credential Manager, launch at login
  ui/index.html                   Main window (state-driven, no framework)
  ui/confirm.html                 Floating confirmation card
  ui/overlay.html                 Transparent drawing overlay (Canvas)
  assets/freefall.ico etc.        Icon resources generated from the project logo
  build.rs                        Copies WebView2Loader.dll next to the executable
  packaging/build-portable.ps1    Portable build script
  README.md                       Crate development notes

clients/core/src/session.rs       Extended: ConfirmPolicy::Ask, answer_confirm, send_audio/end,
                                  live.start/stop, user_stop, voice_out buffer, latest_mapping
clients/core/src/consent.rs       Extended: pending/accept for the UI
clients/core/src/lines.rs         Extended: accepts circle/arrow/highlight/clear v1 draw verbs
clients/protocol/src/lib.rs       Extended: TaskUpdated notes/origin/routine,
                                  LiveState/LiveTranscript/LiveActivity/InkDraw events
clients/windows/                  Upstream Windows backends (capture / UIA / SendInput / hooks /
                                  brain command) — reused directly
clients/windows/packaging/        MSI scripts and checks (updated for the desktop app)
scripts/ci/check_msi.py           MSI check updated (desktop exe, WebView2Loader, icon, Start target)
tests/                            Corresponding Python tests updated
```

The desktop app reuses `freefall-client-core`'s session safety state machine (mode gate, FrameGuard, InputArbiter, privacy clipping, command queue, result reporting) and `freefall-windows`'s Windows API implementations (`Windows.Graphics.Capture`, D3D11, WIC, UI Automation, SendInput, low-level hooks) without rewriting or relaxing any safety logic.

---

## Security and privacy design

- **Dry-run by default**: new sessions are Dry-run; every injected input must pass the mode gate and safety gate.
- **Confirmations never self-approve**: `ConfirmPolicy::Ask` only queues `confirm.request` for the UI; approval must come from a user click. Timeouts and stops answer deny; confirmations arriving after a stop are denied.
- **Explicit Drive consent**: consent lives in settings and the UI dialog; `session.create` only declares `drive_consent: true` after the user agrees.
- **Private mode fails closed**: binds a target process (pid + start time); no window means no frame; a frame from anything else, or after the process exits or its pid is reused, stops capture permanently.
- **Password fields are never read**: the UIA cache request excludes password values; element tables and frame masking are enforced by the upstream privacy module.
- **Disclosure and consent**: the brain's hosted-service recipients are shown at startup; the first time a new recipient appears, a dialog asks before any frame is sent.
- **Owner token**: the app starts the brain with a fresh random token and verifies an HMAC-SHA256 nonce handshake in both directions; the token never crosses the socket and is never written to a file.
- **Keys only in the child process environment**: read from Credential Manager, passed as environment variables to the brain child only; never written to config, logs, or the WebSocket; inherited `*_API_KEY` variables are removed.
- **Overlay excluded from capture**: transparent WebView2 background, click-through, non-focusable, hidden from the taskbar, and excluded from screen captures via `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`.
- **No telemetry**: nothing new is sent anywhere.
- **Esc twice**: the session thread checks low-level hook events on every poll and between commands; a dead hook thread is treated as Esc twice (fail-safe).

---

## Verification

- Shared structured runtime (current checkout, 2026-12-23): `pytest tests/test_computer_use_v2.py tests/test_computer_use_r1_v2.py tests/test_presentation_contract_v2.py tests/test_browser_adapter_v2.py tests/test_window_dirty_event.py -o addopts="" -q` → **43 passed** (mock/unit coverage). Real-device evidence and its exact environment are in `docs/v2/` and come from the shared/Aivela production hook; see [docs/website-claims.md](docs/website-claims.md) for the claim-by-claim status.
- `cargo test --locked` (`freefall-app`, `freefall-client-core`, `freefall-protocol`, `freefall-windows`): all pass (the 7 `freefall-app` tests cover shortcut parsing, settings/arguments, audio resampling, and an injected-key test for the PTT hook, among others).
- `cargo clippy --locked ... --all-targets -- -D warnings`: clean.
- MSI-related Python tests (`test_check_msi.py`, `test_msi_paths.py`, `test_msi_rustflags.py`, `test_windows_msi_installer.py`): pass (the cmd.exe launcher test depends on an interactive local shell).
- End-to-end on a real desktop (legacy runtime; real brain + mock brain): onboarding, settings save and brain restart, mode switching, Drive consent, consent dialog, confirmation approve and timeout-deny, Stop, Esc twice, global PTT hotkey and audio chunks, transparent overlay drawing, single instance, and brain shutdown on exit.
- The release portable build (`freefall.exe` + `WebView2Loader.dll` + icon + runtime DLLs) was launched and verified to render the UI.

---

## Known limitations and roadmap

- **Source preview, no signed installer**: SmartScreen warns on first run of a locally built executable; the MSI also needs an Authenticode certificate and no signed release artifact is published yet.
- **Structured runtime not wired into the Freefall desktop UI**: the shared package and tests are in this repository, and the documented real-device structured runs were made through the Aivela production hook. Freefall desktop UI end-to-end structured tasks are not verified.
- **Freefall desktop UI is not the full Aivela v2 ambient UI**: no glass material adapter and no Aivela v2 feedback-mode/auto-quiet/follow-annotation settings; the overlay supports the v1 draw shapes and outline annotations.
- **MSI must be built where WiX/.NET/PowerShell 7 exist**: scripts and checks are updated, but this machine lacks that toolchain so no MSI was produced here.
- **Live voice and cloud STT/models** need a real API key and a working microphone; in the keyless environment only the protocol and audio path were verified.
- **Overlay covers the primary monitor only**; multi-monitor / mixed-DPI drawing is future work.
- **Full `draw` capability is not advertised yet**: v1 draw lines and `ink.draw` events are handled; the richer `x-draw` grammar (box/step/label/card/pen/marker/erase) awaits integration.
- **Esc twice cannot reach Freefall while an elevated (administrator) window has focus**: a Windows UIPI limitation (documented upstream); solving it fully needs UIAccess plus code signing.

---

## Contribute

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) and the open [issues](https://github.com/jihanuo/freefall-windows/issues). The website source lives on the repository's `gh-pages` branch; capability claims are tracked in [docs/website-claims.md](docs/website-claims.md). Please do not add download buttons or new capability claims without matching evidence in that file. For the independent Aivela brand, see <https://github.com/jihanuo/aivela>.

## Credits and license

- Upstream project: [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall) — the brain, protocol, Rust client core, Windows backends and safety design all come from upstream.
- Freefall for Windows is not affiliated with, sponsored by, or endorsed by OpenAI or by the upstream Freefall maintainers.
- This repository is released under the **MIT** license, see [LICENSE](LICENSE).
