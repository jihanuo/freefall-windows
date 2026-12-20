# V1.2 Desktop Interaction — integration contract (frozen A0)

Baseline: this document is written against the code actually present in the
repository, not against the guide's pseudocode. Every symbol below was read
in `clients/windows-app/src/*.rs` and `ui/*.html` at the A0 commit. When the
guide names something that does not exist, the mapping is stated here.

| Field | Value |
|---|---|
| freefall-windows baseline | `eec6e960481aba4172b39142b2090d873e32f344` (origin/dev) |
| aivela baseline | `441575f5fcaa3ad8d8bdf9392c9b7ed4255014b2` (origin/dev) |
| Crate | `freefall-app` (aivela builds the same crate to `aivela.exe`) |
| UI stack | tao 0.38 + wry 0.58, embedded HTML via `include_str!` |
| WebView2 IPC | `with_ipc_handler` → `MainMsg::Ipc` / `IpcConfirm` / `IpcOverlay` |
| Test entry | `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-app` |

## 1. Existing symbols the new modules must reuse (do not re-implement)

| Symbol | File | Contract |
|---|---|---|
| `UiState` | `src/main.rs` | The Manager snapshot. Stays the source for `index.html`; the floating UI gets its own snapshot (section 4). |
| `MainMsg` | `src/main.rs` | Event-loop message enum. `main.rs` is owned by the integration lead only. |
| `SessionEvent` | `src/session.rs` | Events from the worker to the UI. Extended in section 5 (additive). |
| `UiCommand` | `src/session.rs` | Commands from the UI to the worker. Extended in section 6 (additive). |
| `Hotkey`/`HotkeyEvent`/`HotkeyMonitor` | `src/hotkey.rs` | `PttDown`/`PttUp` only. One monitor per process (`SINK` is a `OnceLock`). |
| `TrayEvent` | `src/tray.rs` | `Show`, `Stop`, `Quit`. Extended with `Quick` (additive). |
| `Mic::start/stop`, `Mic::new(on_chunk)` | `src/audio.rs` | Single stream, paused between holds. Level tap added in section 7. |
| `tts::Speaker` | `src/tts.rs` | `speak`, `stop`. Report callback added in section 7. |
| `Settings` | `src/settings.rs` | `#[serde(default)]`, `%APPDATA%\<product>\settings.json`. Extended in section 8. |
| `Draw(Value)` | `src/session.rs` | v1 shapes with `mapping`/`origin` added in `main.rs`. Overlay keeps `add`/`clear`. |
| `exclude_from_capture(title)` | `src/main.rs` | HWND looked up by title; new windows reuse the by-title helper but pass a unique title. |

There is **no** `Overlay` module, `confirm.html` positioning helper, or task
control in the Rust client today. The guide's `ui/overlay.html` `__overlay.add`
only supports whole-item TTL; incremental ids do not exist yet.

## 2. Module ownership (file ownership is the parallelisation unit)

| ID | Owns (exclusive) | Never touches |
|---|---|---|
| UI-A | `src/interaction.rs` (new), `src/presentation_settings.rs` (new), `src/hotkey.rs` (additive), `src/tray.rs` (additive) | `main.rs`, `settings.rs`, `session.rs`, `audio.rs` |
| UI-B | `src/floating.rs` (new), `ui/floating.html`, `ui/floating.css`, `ui/floating.js` (new) | `main.rs`, `placement.rs`, `interaction.rs` |
| UI-C | `src/placement.rs` (new), `ui/confirm.html` | `main.rs`, `floating.rs` |
| UI-D | `src/session.rs`, `src/audio.rs`, `src/tts.rs` | `main.rs`, `interaction.rs` |
| UI-E | `src/overlay.rs` (new, if needed), `ui/overlay.html` | `session.rs`, `desktop_state` |
| UI-F | `ui/index.html` (+ its private assets) | `main.rs`, `settings.rs` |
| UI-F2 | `src/aivela/**` in the **aivela** repo only | `clients/windows-app/**` |
| UI-G | `tests/` (new files), `scripts/v12/` | module sources |
| Lead | `main.rs`, `settings.rs`, `Cargo.toml`, `Cargo.lock`, `ui/index.html` save call | — |

UI-B, UI-C, UI-E ship libraries; the lead wires them in `main.rs`.

## 3. Interaction state (UI-A)

New types in `src/interaction.rs`, **not** replacements for `UiState`.
`UiState` keeps the Manager data; `Interaction` is the floating UI's state.

```rust
pub enum Surface { Hidden, Icon, Capsule, QuickPanel, Manager }
pub enum MicState { Off, Starting, Listening, Unavailable, Error }
pub enum Speech { Silent, Playing, Interrupting }
pub enum Screen { Off, Authorized, Streaming, Unknown }
pub enum TaskPhase {
    Idle, Planning, Running, Waiting, NeedsApproval,
    Revising, Pausing, Paused, Recovering, Cancelling,
    Completed, Failed, Unknown,
}

pub struct TaskView {
    pub id: String,
    pub revision: Option<u64>,
    pub phase: TaskPhase,
    pub title: String,
    pub verified_count: Option<u64>,
    pub total: Option<u64>,
    pub source: TaskSource, // Session | Aivela | None
}

pub struct Capabilities {
    pub pause: bool, pub resume: bool, pub revise: bool,
    pub cancel: bool, pub target_tracking: bool,
}

pub struct Interaction {
    surface: Surface,
    mic: MicState,
    speech: Speech,
    screen: Screen,
    live_enabled: bool,
    task: Option<TaskView>,
    revision: Option<u64>,
    generation: u64,
    seq: u64,
    confirm: Option<ConfirmView>,
    target: Option<TargetView>,
    capabilities: Capabilities,
    notice: Option<Notice>,
    auto_hide_at: Option<Instant>,   // local monotonic clock
    ...
}
```

### 3.1 Free function contract

```rust
pub fn reduce(state: &mut Interaction, ev: InteractionEvent) -> Reduction
pub fn snapshot(state: &Interaction, settings: &PresentationSettings) -> SnapshotV1
```

`reduce` returns `Reduction { changed: bool, effects: Vec<Effect> }`; the
event loop executes the effects (show/hide windows, send a `UiCommand`).

```rust
pub enum InteractionEvent {
    Seq { seq: u64 },
    Generation { generation: u64 },           // reconnect: clears task/confirm/target
    Ptt(bool),
    Mic(MicState),
    Speech(Speech),
    Screen { state: Screen, scope_label: Option<String> },
    Live(bool),
    Task(TaskView),
    TaskClosed { id: String, phase: TaskPhase },
    Confirm(ConfirmView),
    ConfirmClosed { id: String },
    Target(TargetView),
    Report(Report),                          // status of querying the task
    ControlAck { task_id: String, revision: u64, kind: ControlKind, accepted: bool, error: Option<String> },
    Notice(Notice),
    Tick(Instant),
    Open(Surface),
    Close(Surface),
    Idle,
}
```

`Effect` is a small enum the lead maps to windows and channels:
`ShowCapsule`, `HideToIcon`, `HideAll`, `ShowQuick`, `ShowManager`,
`OpenConfirm`, `Send(UiCommand)`, `Speak(…)/StopSpeaking`, `Refresh`.

### 3.2 Ordering rules (tested by T02)

- A `Seq` lower than or equal to the held `seq` drops the rest of that event.
- A `Generation` lower than the held `generation` drops the whole event.
- A task event with `revision < current.revision` is dropped; equal revision
  with a terminal phase is accepted once.
- `ConfirmClosed` older than the held confirm id is a no-op.
- Terminal phases never regress (a late `Running` for a `Completed` task is
  dropped).

### 3.3 Surface policy (pure; tested by T03)

```
if confirm → Capsule (or existing confirm card stays visible)
else if quick_open || manager_open → that surface
else if mic == Listening/Starting || live_enabled || screen == Streaming
     || task is active (planning/running/waiting/needs approval/pausing/paused/revising/recovering/cancelling)
     → Capsule
else if notice { result } and auto_hide has not fired → Capsule
else if idle_visibility == Icon → Icon
else → Hidden
```

Auto-hide: a terminal result starts `auto_hide_at = now + 3s`; a new
`Task` event clears it; errors, paused and needs-approval never schedule it.
`Tick(now)` fires only when `now >= auto_hide_at`.

## 4. Snapshot v1 (UI-A produces; UI-B/UI-E/Manager consume)

JSON shape (additional fields are optional and must be absent-tolerant):

```json
{
  "schema_version": 1,
  "generation": 12, "seq": 37,
  "surface": "capsule",
  "mic": "listening", "speech": "silent",
  "screen": {"state": "streaming", "scope_label": "Selected window"},
  "live_enabled": true,
  "task": {"id": "task-1", "revision": 2, "phase": "running",
           "title": "Fill the list", "verified_count": 3, "total": null,
           "source": "aivela"},
  "target": {"label": "list.xlsx", "valid": true},
  "capabilities": {"pause": true, "resume": true, "revise": true,
                   "cancel": true, "target_tracking": false},
  "confirmation_pending": false,
  "notice": {"kind": "result", "text": "Done: 5 rows",
             "code": null},
  "mic_level": 0.35
}
```

`mic_level` is written by the lead into the same snapshot from the audio tap
(section 7); UI-A accepts a `Level(f32)` event for it. The snapshot never
carries keys, prompts, control tokens or screenshots.

`surface` in the snapshot is the **computed** surface. `manager_open` and
`quick_open` are internal booleans, not in the JSON.

## 5. SessionEvent additions (UI-D, additive; old match arms gain `_`)

```rust
MicLevel(f32),                       // 10–20 Hz, smoothed RMS
SpeechState { playing: bool, interrupted: bool },
CaptureState { streaming: bool, scope: Option<String> },
TaskState { id: String, revision: u64, phase: String, title: String,
            verified_count: Option<u64>, total: Option<u64> },
TaskControl { task_id: String, revision: u64, kind: String,
              accepted: bool, error: Option<String>, phase: String },
Overlay(OverlayCommand),             // section 9
```

`phase` strings are the Aivela controller vocabulary (`running`, `pausing`,
`paused`, `updating`, `cancelled`, `stopped`, `done`, `failed`, `unknown`)
and the Freefall `TaskUpdated.state` vocabulary (`queued`, `active`, `done`,
`stopped`). UI-A maps both; unknown phases become `TaskPhase::Unknown`.

## 6. UiCommand additions (UI-D)

```rust
TaskControl { task_id: String, revision: u64, op: TaskOp },
StopSpeaking,
```

```rust
pub enum TaskOp { Pause, Resume, Revise { instruction: String }, Cancel }
```

`UiCommand::Stop` stays the only global stop. `resume` carries no
`target_ok`/`last_action_ok`: the backend verifies those (section 11).

### 6.1 Capability negotiation

The worker publishes capabilities once the client is connected / the Aivela
runtime reports `task_control` status. Until then all control capabilities
are `false` and the floating UI disables the buttons. Freefall's brain has no
pause/revise/resume: it keeps only Stop (T10).

## 7. Audio taps (UI-D)

`Mic::new` gains an optional level callback: `FnMut(f32)` fed with a
smoothed RMS (0..1) per 20 ms chunk; the worker throttles to ~15 Hz before
emitting `MicLevel`. The `Speaker` gains an on-change callback
(`playing: bool`) so `SpeechState` follows the real play/stop, including a
`stop()` during playback (`interrupted: true`).

No PCM reaches any WebView. The level is a scalar only.

## 8. Settings additions (lead; UI-A/UI-F request fields)

All with `#[serde(default)]` so older files load:

| key | default | meaning |
|---|---|---|
| `idle_visibility` | `"hidden"` | `hidden` or `icon` |
| `start_in_background` | `true` | hidden start once onboarded |
| `floating_anchor` | `{"edge":"right-bottom","monitor":null,"x":0.9,"y":0.75}` | saved placement |
| `show_screen_feedback` | `true` | hide annotations; never changes capture |
| `auto_hide_result` | `true` | the 3 s result timer |
| `theme` | `"system"` | passed to the WebViews |
| `reduced_motion` | `false` | no pulses |

`PresentationSettings` (UI-A) is the typed view of these fields, independent
of `Settings`, so `interaction.rs` tests without the file system.

## 9. Overlay protocol (UI-E)

The existing `Draw` keeps path 1 (frame pixels + `mapping`/`origin`).

New path 2, absolute global physical pixels, sent as IPC `add_annotation`
(already validated in Rust):

```json
{"op":"upsert","annotation_id":"guide-1","task_id":"task-1",
 "task_revision":2,"generation":12,"seq":41,
 "rect":{"x":1050,"y":426,"w":88,"h":32},
 "label":"Save","style":"outline","ttl_ms":1200}
```

`{"op":"remove","annotation_id":"guide-1"}`, `{"op":"clear", ...}`.

Rust `overlay.rs` exposes:

```rust
pub struct Annotation { id: String, rect: [i32; 4], label: Option<String>,
                        style: Style, ttl_ms: u64, generation: u64,
                        seq: u64, task_revision: u64 }
pub fn validate(a: &Annotation, overlay_width: u32, overlay_height: u32) -> Result<(), Reject>;
```

Rules: rect must lie inside the monitor's physical bounds; a frame-item
without a valid `mapping` is not drawn (no 1920×1080 fallback for
positioning); `clear` invalidates every in-flight upsert with `seq <=
clear.seq`; upsert with a stale `generation`/`seq` is dropped (T05).

`overlay.html` gets `__overlay.upsert(cmd)`, `__overlay.remove(id)`,
`__overlay.clear(gen)`, keeping the old `add`.

## 10. Floating window protocol (UI-B)

IPC (JSON `{"cmd": ...}`):

| cmd | args | Rust response |
|---|---|---|
| `floating_ready` | — | push the whole snapshot |
| `open_quick` / `hide_quick` | — | `Effect::ShowQuick` / `Close(QuickPanel)` |
| `open_manager` | — | `Effect::ShowManager` |
| `submit` | `text` | reuse the Manager `submit` path (trim, non-empty, ≤ 4000 chars) |
| `ptt_start` / `ptt_stop` | — | idempotent mic lifecycle |
| `live` | `enabled` | reuse the Manager `live` path |
| `pause`/`resume`/`cancel` | `task_id`, `revision` | `UiCommand::TaskControl`; only when the capability is on and the id+revision match the snapshot (T07) |
| `revise` | `task_id`, `revision`, `instruction` | as above |
| `stop` | — | `UiCommand::Stop` (always) |
| `drag` | — | `floating.rs` starts a window drag |
| `open_confirmation` | — | show the existing confirm card |

Forbidden in the floating IPC: `confirm_answer`, settings writes, key
writes, anything that starts a process or reads another window.

UI-B exposes to the lead:

```rust
impl Floating {
    pub fn build(event_loop: &EventLoop<MainMsg>, icon: Option<Icon>) -> Result<Floating, String>;
    pub fn set_surface(&self, s: Surface, settings: &PresentationSettings);
    pub fn push(&self, snapshot: &Value);          // skips if unchanged
    pub fn is_ready(&self) -> bool;
}
pub fn execute_script(wv: &WebView, js: &str);     // one guarded helper
```

Window: frameless, always-on-top, skip-taskbar, transparent WebView,
`with_focusable(false)` for Icon/Capsule. QuickPanel (a second, separately
focusable window is allowed if the tao API cannot toggle focus) is only
created on `open_quick`.

Default sizes (DIP): Icon 44×44, Capsule 320×52, QuickPanel 480×280 clamped
to 40 % of the work area height, maximum shell 560 wide.

## 11. Aivela task control (UI-F2, backend only)

The existing `TaskControlServer` (`src/aivela/integration/task_control.py`)
accepts `health`, `run_action`, `observe`, `stop`. New ops — additive,
unknown ops still refused:

```json
{"op":"status"}            -> {"ok":true,"value":{...section 11.1}}
{"op":"capabilities"}      -> {"ok":true,"value":{"pause":true,...}}
{"op":"pause","task_id":"t"} 
{"op":"resume","task_id":"t"}
{"op":"update","task_id":"t","revision":2,"instruction":"...","constraints":{}}
{"op":"cancel","task_id":"t"}
{"op":"stop_speaking"}     -> clears TTS only; the task keeps running
{"op":"watch","since":0}   -> {"ok":true,"value":{"seq":7,"events":[...]}} (throttle on the client)
```

Every answer carries `request_id`, and for `run_action`, `bind`, `stop` the
server includes `task_id` and `revision`:

```json
{"ok":true,"value":{"request_id":"r-1","task_id":"t","revision":2,
                    "accepted":true,"phase":"pausing"}}
```

`accepted` means the controller was called; it does not mean done. The
controller's real state (`phase`) is returned in `status`.

### 11.1 `status` value

```json
{"seq": 7,
 "capabilities": {"pause":true,"resume":true,"revise":true,"cancel":true,
                  "target_tracking":true,"stop_speaking":true},
 "task": {"id":"t","revision":2,"phase":"running","title":"",
          "verified_count":3,"total":null},
 "desktop": {"authorized":true,"window":"list.xlsx","revision":12},
 "target": {"label":"list.xlsx","rect":[1050,426,88,32],"valid":true}}
```

`title` is carried from `controller.states[tid]` only if a trusted field
exists; otherwise it is `""`. `verified_count` comes from
`TaskController._progress` (journal), never from the model.

### 11.2 resume / revise safety

`resume` and `update` are refused unless the caller passes the trusted
verification the controller requires. The desktop client cannot assert
`target_ok`/`last_action_ok`. The server computes them:

- `resume`: `TaskRuntime` still has the task, `DesktopState.authorized`,
  the scope window key unchanged, the last journal action resolved, and
  `Recovery.verify_last` returns `skip`/`execute`. Otherwise
  `{"ok":false,"kind":"refused","error":"target or last action not verified"}`.
- `update`: the caller's `revision` must equal the controller revision
  (else `stale`); the controller bumps it, the old bindings are void.

### 11.3 Where the Rust client reads it

`session.rs` (UI-D) polls `status` at 2 Hz while a panel is visible and 0.5 Hz
otherwise, on the worker thread, and emits `TaskState`. No HTTP from JS.

## 12. Aivela desktop-state follow (UI-F2)

`subscribe` op:

```json
{"op":"subscribe","entity":{"entity_id":"path|role#id","task_id":"t"}}
-> {"ok":true,"value":{"annotation_id":"a-7","rect":[1050,426,88,32],
                        "label":"Save","desktop_revision":12}}
```

The server resolves with `entities.resolve(entity_id, refs, current_table_id)`
and, when `found`, returns the ref's rect. It emits an `upsert` on each new
table while authorized and a `remove` when `resolve` gives `gone` /
`ambiguous` / `stale_table` / `revoked`. Polling is the adapter's job:
`DesktopState.changes_since` on the client, 250 ms, only while a task is
active and capture is authorized.

## 13. Trusted-data boundary

- JS may send intents only (section 10 table). Rust re-checks the task id,
  revision and capability before forwarding.
- `revision`/`generation` originate from `session.rs` or the Aivela controller.
- The confirm card remains the only approve channel and keeps the
  `confirm_id` check in `main.rs`.

## 14. Out of scope (guide §11.3)

No React/Electron/Tauri, no second audio thread, no second agent session, no
new DB, no new model, no unauthenticated port.
