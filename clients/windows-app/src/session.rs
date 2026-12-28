//! The session worker thread.
//!
//! Owns the WebSocket client (`freefall-client-core`), the Windows backends
//! (`freefall-windows`), the low-level input monitor (Esc twice, takeover)
//! and the agent voice player. The UI sends [`UiCommand`]s over a channel and
//! receives [`SessionEvent`]s through a callback that marshals them onto the
//! UI event loop.

use std::collections::HashMap;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::time::{Duration, Instant};

use freefall_client_core::consent;
use freefall_client_core::disclosure;
use freefall_client_core::privacy::{CaptureScope, TargetBinding, private_display};
use freefall_client_core::protocol::{BrainEvent, CommandResult, ErrorEvent, Mode, Point, SessionCreated};
use freefall_client_core::safety::{ConfirmPolicy, Decision};
use freefall_client_core::session::{Client, ClientConfig};
use freefall_client_core::transport::WsTransport;
use freefall_windows as fw;
use freefall_windows::win::{self, monitor::Monitor};
use serde_json::Value;

use crate::audio::Player;

/// A task-control request the worker forwards to the Aivela bridge. The
/// bridge owns the transport; the worker only checks capability, task id and
/// revision before sending (contract section 13) and turns the bridge's
/// answer back into [`SessionEvent::TaskControl`] through
/// [`UiCommand::ControlResult`].
#[derive(Debug, Clone, PartialEq)]
pub struct ControlRequest {
    pub task_id: String,
    pub revision: u64,
    pub op: TaskOp,
}

/// What the floating UI asked about the running task (contract section 6).
#[derive(Debug, Clone, PartialEq, serde::Serialize)]
pub enum TaskOp {
    Pause,
    Resume,
    Revise { instruction: String },
    Cancel,
}

impl TaskOp {
    /// The wire name used in `TaskControl { kind }` and the Aivela op table.
    pub fn kind(&self) -> &'static str {
        match self {
            TaskOp::Pause => "pause",
            TaskOp::Resume => "resume",
            TaskOp::Revise { .. } => "revise",
            TaskOp::Cancel => "cancel",
        }
    }

    /// Which capability a task must advertise for this op to be allowed.
    fn allowed_by(&self, c: &Capabilities) -> bool {
        match self {
            TaskOp::Pause => c.pause,
            TaskOp::Resume => c.resume,
            TaskOp::Revise { .. } => c.revise,
            TaskOp::Cancel => c.cancel,
        }
    }
}

/// What a brain can do to a running task (contract section 6.1). All false
/// until published; the Freefall brain never publishes anything but false.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, serde::Serialize)]
pub struct Capabilities {
    pub pause: bool,
    pub resume: bool,
    pub revise: bool,
    pub cancel: bool,
    pub target_tracking: bool,
}

impl Capabilities {
    pub const NONE: Capabilities = Capabilities {
        pause: false,
        resume: false,
        revise: false,
        cancel: false,
        target_tracking: false,
    };

    /// True when no task control is offered at all (Freefall's brain).
    pub fn all_false(&self) -> bool {
        *self == Capabilities::NONE
    }
}

/// A task state published by an external brain (the Aivela bridge), the same
/// fields as [`SessionEvent::TaskState`]. The bridge fills it from the
/// controller's `status` value and sends [`UiCommand::PublishTask`].
#[derive(Debug, Clone, PartialEq, serde::Serialize)]
pub struct ExternalTask {
    pub id: String,
    pub revision: u64,
    pub phase: String,
    pub title: String,
    pub verified_count: Option<u64>,
    pub total: Option<u64>,
}

/// One overlay instruction for the annotation webview (contract section 9).
/// Coordinates inside `Upsert` are whatever the overlay already understands
/// (the v1 frame shapes with `mapping`/`origin`, or a validated annotation).
#[derive(Debug, Clone, PartialEq, serde::Serialize)]
pub enum OverlayCommand {
    /// Add or replace one annotation. Carries a `shape` for the v1 path and
    /// an `annotation_id`-style id for path 2 when the brain provides one.
    Upsert(Value),
    /// Remove one annotation by id.
    Remove(String),
    /// Drop every annotation issued with `seq <= this seq` (contract 9).
    /// `generation` scopes the clear to one controller/session generation.
    Clear { generation: u64, seq: u64 },
}

/// Everything that decides the shape of a session (a change reconnects).
#[derive(Debug, Clone, PartialEq)]
pub struct Configure {
    pub brain_url: String,
    pub owner_token: Option<String>,
    pub mode: Mode,
    pub private_app: String,
    pub drive_consent: bool,
}

#[derive(Debug)]
pub enum UiCommand {
    Configure(Configure),
    Submit(String),
    Stop,
    Confirm {
        confirm_id: String,
        approved: bool,
    },
    ConsentAccept {
        recipients: Vec<String>,
    },
    ConsentDecline,
    Live {
        on: bool,
        provider: Option<String>,
        speak: bool,
    },
    PttStart,
    CancelRecording,
    AudioChunk(Vec<u8>),
    AudioEnd,
    ListApps,
    /// A smoothed microphone level (0..1) from `audio::Mic`'s level tap. The
    /// worker throttles it to ~15 Hz and ignores duplicates before emitting
    /// [`SessionEvent::MicLevel`].
    MicLevel(f32),
    /// Ask the brain to pause/resume/revise/cancel the task; checked against
    /// the published capabilities, task id and revision first.
    TaskControl {
        task_id: String,
        revision: u64,
        op: TaskOp,
    },
    /// Silence speech (the player and the SAPI voice) without touching the
    /// task. `Stop` remains the only global stop.
    StopSpeaking,
    /// The Aivela bridge publishes the running task; `None` clears it.
    PublishTask(Option<ExternalTask>),
    /// The Aivela bridge publishes what the controller can do; the Freefall
    /// worker publishes `Capabilities::NONE` on Configure.
    PublishCapabilities(Capabilities),
    /// The bridge's answer to a forwarded [`ControlRequest`].
    ControlResult {
        task_id: String,
        revision: u64,
        kind: String,
        accepted: bool,
        error: Option<String>,
        phase: String,
    },
    Shutdown,
}

#[derive(Debug, Clone, PartialEq, serde::Serialize)]
pub struct AppInfo {
    pub exe: String,
    pub title: String,
}

#[derive(Debug, Clone)]
pub enum SessionEvent {
    Status {
        phase: String,
        detail: String,
        verified: bool,
    },
    Disclosure {
        line: String,
        recipients: Vec<String>,
    },
    ConsentNeeded {
        recipients: Vec<String>,
    },
    Task {
        id: String,
        state: String,
        title: String,
        notes: Vec<String>,
    },
    Label {
        label: String,
        detail: Option<String>,
    },
    Commands {
        /// (cmd_id, line) pairs the brain asked to run.
        cmds: Vec<(String, String)>,
    },
    Result {
        cmd_id: String,
        line: Option<String>,
        ok: bool,
        error: Option<String>,
    },
    Say(String),
    Error {
        code: String,
        message: String,
    },
    Confirm {
        confirm_id: String,
        summary: String,
        countdown_s: f64,
    },
    ConfirmDone {
        confirm_id: String,
        approved: bool,
        timed_out: bool,
    },
    Live {
        on: bool,
        provider: Option<String>,
        error: Option<String>,
    },
    Transcript {
        role: String,
        text: String,
        is_final: bool,
    },
    Apps(Vec<AppInfo>),
    Stopped {
        by_user: bool,
    },
    Ptt {
        recording: bool,
        error: Option<String>,
    },
    Draw(Value),
    /// The same drawing as [`SessionEvent::Draw`], in the overlay command
    /// form UI-E consumes (contract section 9). `Draw` stays for the Manager.
    Overlay(OverlayCommand),
    /// The smoothed microphone level, 0..1, ~15 Hz, duplicates dropped.
    MicLevel(f32),
    /// Speech started or stopped. `interrupted` is true only when a `stop`
    /// cut speech that was still queued or playing.
    SpeechState {
        playing: bool,
        interrupted: bool,
    },
    /// The worker's real frame-send state: `active || live`. `scope` is the
    /// bound private app, or `None` for the whole screen.
    CaptureState {
        streaming: bool,
        scope: Option<String>,
    },
    /// The running task, from either brain. `phase` uses the contract
    /// vocabulary (controller words and Freefall `queued/active/done/stopped`
    /// are both mapped, see [`phase_of_freefall`]).
    TaskState {
        id: String,
        revision: u64,
        phase: String,
        title: String,
        verified_count: Option<u64>,
        total: Option<u64>,
    },
    /// Answer to a [`UiCommand::TaskControl`]. `accepted` means the
    /// controller was called; it does not mean the op is done.
    TaskControl {
        task_id: String,
        revision: u64,
        kind: String,
        accepted: bool,
        error: Option<String>,
        phase: String,
    },
    /// What the current brain can do to its task. All false for Freefall.
    Capabilities {
        pause: bool,
        resume: bool,
        revise: bool,
        cancel: bool,
        target_tracking: bool,
    },
    Log(String),
}

pub type Emit = Box<dyn Fn(SessionEvent) + Send + 'static>;

/// Optional callbacks the lead wires in `main.rs`.
#[derive(Default)]
pub struct SpawnHooks {
    /// Where forwarded task-control requests go (the Aivela bridge owns the
    /// receiving end). `None` means task control is refused.
    pub control: Option<Sender<ControlRequest>>,
    /// Silences the SAPI voice for [`UiCommand::StopSpeaking`]. The speaker
    /// lives in `main.rs`, so the worker cannot reach it directly; this hook
    /// is called on the worker thread. `None` means only the PCM player is
    /// stopped.
    pub stop_voice: Option<Box<dyn Fn() + Send + 'static>>,
}

pub fn spawn(emit: Emit) -> (Sender<UiCommand>, std::thread::JoinHandle<()>) {
    spawn_with_hooks(emit, SpawnHooks::default())
}

/// As [`spawn`], with a channel for forwarded task-control requests and no
/// voice-stop hook (contract section 6.1).
pub fn spawn_with_control(
    emit: Emit,
    control: Option<Sender<ControlRequest>>,
) -> (Sender<UiCommand>, std::thread::JoinHandle<()>) {
    spawn_with_hooks(
        emit,
        SpawnHooks {
            control,
            stop_voice: None,
        },
    )
}

pub fn spawn_with_hooks(emit: Emit, hooks: SpawnHooks) -> (Sender<UiCommand>, std::thread::JoinHandle<()>) {
    let (tx, rx) = channel();
    let handle = std::thread::Builder::new()
        .name("freefall-session".into())
        .spawn(move || worker(rx, emit, hooks))
        .expect("spawn session worker");
    (tx, handle)
}

fn worker(rx: Receiver<UiCommand>, emit: Emit, hooks: SpawnHooks) {
    // SAFETY: COM is initialized once on this thread for UI Automation and
    // Windows.Graphics.Capture. A failed init (already initialized) is fine.
    #[cfg(windows)]
    unsafe {
        let _ = windows::Win32::System::Com::CoInitializeEx(None, windows::Win32::System::Com::COINIT_MULTITHREADED);
    }
    let mut w = Worker::new(emit, hooks);
    loop {
        match rx.recv_timeout(Duration::from_millis(25)) {
            Ok(UiCommand::Shutdown) => break,
            Ok(cmd) => w.on_command(cmd),
            Err(RecvTimeoutError::Timeout) => {}
            Err(RecvTimeoutError::Disconnected) => break,
        }
        w.tick();
    }
    w.shutdown();
}

struct Run {
    client: Client<WsTransport>,
}

const FRAME_INTERVAL: Duration = Duration::from_millis(450);
const STATE_INTERVAL: Duration = Duration::from_secs(1);
/// ~15 Hz for the microphone level (contract section 7: 10–20 Hz).
const MIC_LEVEL_INTERVAL: Duration = Duration::from_millis(66);
/// Levels closer than this are the same value for the UI (no event).
const MIC_LEVEL_EPSILON: f32 = 0.005;

/// Throttles the 50 Hz level tap to ~15 Hz and drops duplicates. Pure except
/// for the clock it is handed, so it is tested with synthetic instants.
struct LevelThrottle {
    last: Option<(Instant, f32)>,
}

impl LevelThrottle {
    fn new() -> LevelThrottle {
        LevelThrottle { last: None }
    }

    /// `Some(level)` when this level should be emitted.
    fn accept(&mut self, level: f32, now: Instant) -> Option<f32> {
        if !level.is_finite() {
            return None;
        }
        let level = level.clamp(0.0, 1.0);
        if let Some((at, _last)) = self.last
            && now.duration_since(at) < MIC_LEVEL_INTERVAL
        {
            return None;
        }
        // A repeated value at an allowed time is still a duplicate.
        if self
            .last
            .is_some_and(|(_, last)| (last - level).abs() < MIC_LEVEL_EPSILON)
        {
            self.last = Some((now, level));
            return None;
        }
        self.last = Some((now, level));
        Some(level)
    }

    fn reset(&mut self) {
        self.last = None;
    }
}

/// The player's `playing` transitions, shared with the worker. The player
/// listener runs on the worker thread (from `push_pcm`/`stop`), so a plain
/// flag set plus a dirty bit is enough; the worker drains it in `tick`.
#[derive(Default)]
struct SpeechTap {
    playing: AtomicBool,
    interrupted: AtomicBool,
    dirty: AtomicBool,
}

impl SpeechTap {
    /// Build the detailed `Player::set_speech_listener` callback for this
    /// tap: natural queue drain is Completed, a cut `stop()` is Stopped.
    fn listener(self: &Arc<Self>) -> crate::audio::UpdateListener {
        let tap = self.clone();
        Box::new(move |update: crate::audio::SpeechUpdate| {
            match update {
                crate::audio::SpeechUpdate::Playing => {
                    tap.playing.store(true, Ordering::Relaxed);
                    tap.interrupted.store(false, Ordering::Relaxed);
                }
                crate::audio::SpeechUpdate::Completed => {
                    tap.playing.store(false, Ordering::Relaxed);
                    tap.interrupted.store(false, Ordering::Relaxed);
                }
                crate::audio::SpeechUpdate::Stopped => {
                    tap.playing.store(false, Ordering::Relaxed);
                    tap.interrupted.store(true, Ordering::Relaxed);
                }
            }
            tap.dirty.store(true, Ordering::Relaxed);
        })
    }

    /// `Some((playing, interrupted))` when something changed; clears `dirty`.
    fn take(&self) -> Option<(bool, bool)> {
        if !self.dirty.swap(false, Ordering::Relaxed) {
            return None;
        }
        Some((
            self.playing.load(Ordering::Relaxed),
            self.interrupted.load(Ordering::Relaxed),
        ))
    }
}

struct Worker {
    emit: Emit,
    cfg: Option<Configure>,
    run: Option<Run>,
    gate: consent::Gate,
    recipients: Vec<String>,
    /// Text submitted before consent was asked for; sent once accepted.
    pending_text: Option<String>,
    active: bool,
    live: bool,
    ptt: bool,
    last_frame: Instant,
    last_state: Instant,
    last_capture_error: Option<Instant>,
    seen_results: usize,
    cmd_lines: HashMap<String, String>,
    confirms: Vec<(String, Instant)>,
    player: Option<Player>,
    player_failed: bool,
    /// Last emitted capture state: `(streaming, scope)`.
    capture: Option<(bool, Option<String>)>,
    mic_level: LevelThrottle,
    speech: Arc<SpeechTap>,
    /// What the current brain can do to a task; all false by default and for
    /// Freefall (published on every Configure).
    capabilities: Capabilities,
    /// The last task an external brain published: `(id, revision)`. Task
    /// control is only accepted for exactly this task and revision.
    external_task: Option<(String, u64)>,
    /// The last phase seen for the task, echoed in refused TaskControl
    /// answers so the UI never blanks its phase.
    task_phase: String,
    /// Where forwarded control requests go (the Aivela bridge).
    control: Option<Sender<ControlRequest>>,
    /// Silences the SAPI voice for `StopSpeaking` (owned by `main.rs`).
    stop_voice: Option<Box<dyn Fn() + Send + 'static>>,
    /// Monotonic sequence for overlay commands from this worker.
    overlay_seq: u64,
}

impl Worker {
    fn new(emit: Emit, hooks: SpawnHooks) -> Worker {
        Worker {
            emit,
            cfg: None,
            run: None,
            gate: consent::Gate::new(consent::default_path(), false, Box::new(|_| None)),
            recipients: Vec::new(),
            pending_text: None,
            active: false,
            live: false,
            ptt: false,
            last_frame: Instant::now(),
            last_state: Instant::now(),
            last_capture_error: None,
            seen_results: 0,
            cmd_lines: HashMap::new(),
            confirms: Vec::new(),
            player: None,
            player_failed: false,
            capture: None,
            mic_level: LevelThrottle::new(),
            speech: Arc::new(SpeechTap::default()),
            capabilities: Capabilities::NONE,
            external_task: None,
            task_phase: "unknown".into(),
            control: hooks.control,
            stop_voice: hooks.stop_voice,
            overlay_seq: 0,
        }
    }

    fn emit(&self, ev: SessionEvent) {
        (self.emit)(ev);
    }

    fn status(&self, phase: &str, detail: &str) {
        let verified = self.cfg.as_ref().is_some_and(|c| c.owner_token.is_some());
        self.emit(SessionEvent::Status {
            phase: phase.into(),
            detail: detail.into(),
            verified,
        });
    }

    /// Publish what the current brain can do; the UI disables buttons for
    /// every false capability. Always emitted (even when unchanged) so a UI
    /// built before the Configure still learns the state.
    fn publish_capabilities(&mut self, c: Capabilities) {
        self.capabilities = c;
        self.emit(SessionEvent::Capabilities {
            pause: c.pause,
            resume: c.resume,
            revise: c.revise,
            cancel: c.cancel,
            target_tracking: c.target_tracking,
        });
    }

    /// Streaming is exactly the worker's own frame-send condition
    /// (`active || live`), which is what actually drives `capture_once`.
    /// The scope is the bound private app, or `None` for the full screen; the
    /// UI turns that into its own label.
    fn sync_capture(&mut self) {
        let streaming = self.active || self.live;
        let scope = self
            .cfg
            .as_ref()
            .map(|c| c.private_app.trim())
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        if self.capture == Some((streaming, scope.clone())) {
            return;
        }
        self.capture = Some((streaming, scope.clone()));
        self.emit(SessionEvent::CaptureState { streaming, scope });
    }

    /// A task-control command from the floating UI. The worker is the one
    /// place that checks the capability, the task id and the revision
    /// (contract section 13), then forwards to the bridge.
    fn on_task_control(&mut self, task_id: String, revision: u64, op: TaskOp) {
        let kind = op.kind();
        let refuse = |w: &mut Worker, error: &str| {
            w.emit(SessionEvent::TaskControl {
                task_id: task_id.clone(),
                revision,
                kind: kind.to_string(),
                accepted: false,
                error: Some(error.to_string()),
                phase: w.task_phase.clone(),
            });
        };
        if !op.allowed_by(&self.capabilities) {
            refuse(self, "not supported");
            return;
        }
        let matches = matches!(self.external_task.as_ref(), Some((id, rev)) if id == &task_id && *rev == revision);
        if !matches {
            refuse(self, "task changed");
            return;
        }
        let Some(control) = &self.control else {
            refuse(self, "not supported");
            return;
        };
        // Forwarded: the bridge answers through `UiCommand::ControlResult`,
        // and that answer (not this forward) becomes the TaskControl event.
        let request = ControlRequest {
            task_id: task_id.clone(),
            revision,
            op,
        };
        if control.send(request).is_err() {
            refuse(self, "not supported");
        }
    }

    /// Stop speaking only: the player and the SAPI voice. The task and the
    /// session keep running (the Aivela `stop_speaking` op, contract 11).
    fn stop_speaking(&mut self) {
        let mut interrupted = false;
        if let Some(p) = &self.player {
            p.stop();
            interrupted = p.last_stop_was_interrupt();
        }
        if let Some(stop) = &self.stop_voice {
            stop();
        }
        // The player listener (if wired) marks the tap; report the
        // transition here as well so a stop that found the queue empty does
        // not leave the UI guessing.
        self.speech.dirty.store(false, Ordering::Relaxed);
        self.emit(SessionEvent::SpeechState {
            playing: false,
            interrupted,
        });
    }

    fn on_command(&mut self, cmd: UiCommand) {
        match cmd {
            UiCommand::Shutdown => {}
            UiCommand::Configure(cfg) => {
                if self.cfg.as_ref() != Some(&cfg) {
                    let had_run = self.run.is_some();
                    self.run = None;
                    self.cfg = Some(cfg);
                    self.active = false;
                    self.live = false;
                    self.ptt = false;
                    self.seen_results = 0;
                    self.cmd_lines.clear();
                    self.clear_confirms();
                    // A new Configure is a new brain: Freefall offers no task
                    // control (only Stop), so every button is disabled until
                    // an external bridge publishes otherwise (contract 6.1).
                    self.publish_capabilities(Capabilities::NONE);
                    self.external_task = None;
                    self.task_phase = "unknown".into();
                    self.mic_level.reset();
                    self.capture = None;
                    self.sync_capture();
                    if had_run {
                        self.status(
                            "waiting",
                            "Settings changed: the session reconnects on the next request",
                        );
                    } else {
                        self.status("waiting", "Ready");
                    }
                }
            }
            UiCommand::Submit(text) => {
                let text = text.trim().to_string();
                if text.is_empty() {
                    return;
                }
                if let Err(e) = self.ensure_client() {
                    self.emit(SessionEvent::Error {
                        code: "brain".into(),
                        message: e,
                    });
                    self.status("error", "Cannot reach the brain");
                    return;
                }
                let pending = self.gate.pending(&self.recipients);
                if !pending.is_empty() {
                    self.pending_text = Some(text);
                    self.emit(SessionEvent::ConsentNeeded {
                        recipients: self.recipients.clone(),
                    });
                    return;
                }
                self.proceed_send(text);
            }
            UiCommand::ConsentAccept { recipients } => {
                let _ = self.gate.accept(&recipients);
                if let Some(text) = self.pending_text.take() {
                    if let Err(e) = self.ensure_client() {
                        self.emit(SessionEvent::Error {
                            code: "brain".into(),
                            message: e,
                        });
                        return;
                    }
                    self.proceed_send(text);
                }
            }
            UiCommand::ConsentDecline => {
                self.pending_text = None;
                self.status("waiting", "Nothing was sent: you did not accept");
            }
            UiCommand::Confirm { confirm_id, approved } => {
                let mut sent = None;
                let mut log = None;
                if let Some(run) = self.run.as_mut() {
                    match run.client.answer_confirm(&confirm_id, approved) {
                        Ok(()) => sent = Some(approved && !run.client.stopped()),
                        Err(e) => log = Some(e),
                    }
                }
                if let Some(e) = log {
                    self.emit(SessionEvent::Log(e));
                }
                self.confirms.retain(|(id, _)| id != &confirm_id);
                if let Some(approved) = sent {
                    self.emit(SessionEvent::ConfirmDone {
                        confirm_id,
                        approved,
                        timed_out: false,
                    });
                }
            }
            UiCommand::Stop => self.stop_all(true),
            UiCommand::Live { on, provider, speak } => {
                if on {
                    if let Err(e) = self.ensure_client() {
                        self.emit(SessionEvent::Error {
                            code: "brain".into(),
                            message: e,
                        });
                        return;
                    }
                    if let Some(run) = self.run.as_mut() {
                        match run.client.send_live_start(provider.as_deref(), speak) {
                            Ok(()) => {
                                self.live = true;
                                self.last_frame = Instant::now() - FRAME_INTERVAL;
                                (self.emit)(SessionEvent::Live {
                                    on: true,
                                    provider,
                                    error: None,
                                });
                            }
                            Err(e) => {
                                (self.emit)(SessionEvent::Error {
                                    code: "live".into(),
                                    message: e,
                                });
                            }
                        }
                    }
                } else {
                    self.live_off();
                }
            }
            UiCommand::CancelRecording => {
                if self.ptt {
                    self.ptt = false;
                    if let Some(run) = self.run.as_mut() {
                        let _ = run.client.cancel_audio();
                    }
                    self.emit(SessionEvent::Ptt {
                        recording: false,
                        error: None,
                    });
                }
            }
            UiCommand::PttStart => {
                if self.active || self.live {
                    self.emit(SessionEvent::Ptt {
                        recording: false,
                        error: Some("voice_unavailable".into()),
                    });
                    return;
                }
                if self.live {
                    self.live_off();
                }
                if let Err(e) = self.ensure_client() {
                    self.emit(SessionEvent::Ptt {
                        recording: false,
                        error: Some(e),
                    });
                    return;
                }
                if !self.gate.pending(&self.recipients).is_empty() {
                    self.emit(SessionEvent::ConsentNeeded {
                        recipients: self.recipients.clone(),
                    });
                    self.emit(SessionEvent::Ptt {
                        recording: false,
                        error: Some("consent_required".into()),
                    });
                    return;
                }
                self.ptt = true;
                self.emit(SessionEvent::Ptt {
                    recording: true,
                    error: None,
                });
            }
            UiCommand::AudioChunk(bytes) => {
                if !self.ptt && !self.live {
                    return;
                }
                let mut err = None;
                if let Some(run) = self.run.as_mut()
                    && let Err(e) = run.client.send_audio(&bytes)
                {
                    err = Some(e);
                }
                if let Some(e) = err {
                    self.emit(SessionEvent::Log(format!("audio: {e}")));
                }
            }
            UiCommand::AudioEnd => {
                if !self.ptt {
                    return;
                }
                self.ptt = false;
                if let Some(run) = self.run.as_mut() {
                    let pointer = cursor_pos();
                    let _ = run.client.send_audio_end(pointer);
                }
                self.emit(SessionEvent::Ptt {
                    recording: false,
                    error: None,
                });
            }
            UiCommand::ListApps => {
                self.emit(SessionEvent::Apps(list_apps()));
            }
            UiCommand::MicLevel(level) => {
                if let Some(level) = self.mic_level.accept(level, Instant::now()) {
                    self.emit(SessionEvent::MicLevel(level));
                }
            }
            UiCommand::TaskControl { task_id, revision, op } => self.on_task_control(task_id, revision, op),
            UiCommand::StopSpeaking => self.stop_speaking(),
            UiCommand::PublishTask(task) => {
                match task {
                    Some(t) => {
                        self.external_task = Some((t.id.clone(), t.revision));
                        self.task_phase = t.phase.clone();
                        self.emit(SessionEvent::TaskState {
                            id: t.id,
                            revision: t.revision,
                            phase: t.phase,
                            title: t.title,
                            verified_count: t.verified_count,
                            total: t.total,
                        });
                    }
                    None => {
                        // No task: forget the id so a stale control cannot
                        // match a newly published one.
                        self.external_task = None;
                    }
                }
            }
            UiCommand::PublishCapabilities(c) => self.publish_capabilities(c),
            UiCommand::ControlResult {
                task_id,
                revision,
                kind,
                accepted,
                error,
                phase,
            } => {
                if matches!(self.external_task.as_ref(), Some((id, rev)) if id == &task_id && *rev == revision) {
                    self.task_phase = phase.clone();
                }
                self.emit(SessionEvent::TaskControl {
                    task_id,
                    revision,
                    kind,
                    accepted,
                    error,
                    phase,
                });
            }
        }
    }

    /// Connect and open the session if not already open and alive.
    fn ensure_client(&mut self) -> Result<(), String> {
        if let Some(run) = &self.run {
            if !run.client.stopped() {
                return Ok(());
            }
        }
        self.run = None;
        self.seen_results = 0;
        self.cmd_lines.clear();
        let cfg = self.cfg.clone().ok_or("Freefall is not configured yet")?;
        let mode = cfg.mode;
        let target: Option<TargetBinding> = if cfg.private_app.trim().is_empty() {
            None
        } else {
            Some(
                win::find_target(cfg.private_app.trim())
                    .map_err(|e| format!("Cannot bind to {}: {e}", cfg.private_app.trim()))?,
            )
        };
        let backends = win::backends(target, mode == Mode::Background)?;
        let displays = backends.capture.displays();
        if displays.is_empty() {
            return Err("no display found".into());
        }
        let scope = match target {
            Some(t) => {
                let display = if displays.len() == 1 {
                    displays[0].id
                } else {
                    private_display(t, &displays, &backends.capture.windows()).ok_or_else(|| {
                        format!(
                            "No visible window of {:?} on any display. Bring it on screen and try again.",
                            cfg.private_app
                        )
                    })?
                };
                CaptureScope::Private {
                    display,
                    binding: t,
                    name: cfg.private_app.clone(),
                }
            }
            None => {
                let display = displays
                    .iter()
                    .find(|d| d.id == 1)
                    .map(|d| d.id)
                    .unwrap_or(displays[0].id);
                CaptureScope::FullScreen { display }
            }
        };
        let mut client_cfg = ClientConfig::new(fw::CLIENT_NAME);
        client_cfg.owner_token = cfg.owner_token.clone();
        client_cfg.mode = mode;
        client_cfg.scope = scope;
        client_cfg.drive_consent = mode == Mode::Drive && cfg.drive_consent;
        // AUI: the app has a confirmation card; confirmations never approve
        // themselves (only the user's click answers one).
        client_cfg.confirm = ConfirmPolicy::Ask;
        client_cfg.extra_capabilities = vec!["voice.out".into(), "live".into()];

        let transport = WsTransport::connect(&cfg.brain_url, Duration::from_secs(5))
            .map_err(|e| format!("cannot reach the brain: {e}"))?;
        let monitor = Monitor::start()?;
        let mut client = Client::new(client_cfg, transport, backends);
        client.set_user_monitor(Box::new(move || monitor.drain()));
        client.set_opener(Box::new(open_with_shell));
        let created = client.start(Duration::from_secs(5))?;
        self.on_created(&created, &cfg);
        self.run = Some(Run { client });
        Ok(())
    }

    fn on_created(&mut self, created: &SessionCreated, cfg: &Configure) {
        let line = disclosure::line(created, &disclosure::env_base_url);
        let mut recipients = disclosure::recipients(created, &disclosure::env_base_url);
        if let Some(remote) = disclosure::brain_recipient(&cfg.brain_url) {
            recipients.push(remote);
        }
        self.recipients = recipients.clone();
        self.emit(SessionEvent::Disclosure { line, recipients });
        let detail = match (&created.provider, &created.stt) {
            (Some(p), Some(s)) => format!("{p} · speech {s}"),
            (Some(p), None) => p.clone(),
            _ => "Connected".into(),
        };
        let verified = cfg.owner_token.is_some();
        self.emit(SessionEvent::Status {
            phase: "waiting".into(),
            detail,
            verified,
        });
    }

    fn proceed_send(&mut self, text: String) {
        let mut outcome: Result<(), String> = Ok(());
        let mut no_frame = false;
        if let Some(run) = self.run.as_mut() {
            match run.client.capture_once() {
                Ok(true) => {}
                Ok(false) => no_frame = true,
                Err(e) => outcome = Err(e),
            }
            if outcome.is_ok()
                && let Err(e) = run.client.send_text(&text)
            {
                outcome = Err(e);
            }
        }
        if no_frame {
            self.emit(SessionEvent::Log("first capture sent no frame".into()));
        }
        match outcome {
            Ok(()) => {
                self.active = true;
                self.last_frame = Instant::now();
                self.status("busy", "Working…");
            }
            Err(e) => self.emit(SessionEvent::Error {
                code: "capture".into(),
                message: e,
            }),
        }
    }

    fn live_off(&mut self) {
        if self.live {
            if let Some(run) = self.run.as_mut() {
                let _ = run.client.send_live_stop();
            }
            self.live = false;
            if let Some(p) = &self.player {
                p.stop();
            }
            self.emit(SessionEvent::Live {
                on: false,
                provider: None,
                error: None,
            });
        }
    }

    fn stop_all(&mut self, by_user: bool) {
        self.live = false;
        self.active = false;
        self.ptt = false;
        if let Some(p) = &self.player {
            p.stop();
        }
        if let Some(run) = self.run.as_mut() {
            let _ = run.client.user_stop();
        }
        self.run = None;
        self.clear_confirms();
        self.emit(SessionEvent::Stopped { by_user });
        self.status("waiting", "Stopped");
    }

    fn tick(&mut self) {
        let mut events: Vec<BrainEvent> = Vec::new();
        let mut drop_run = false;
        let pointer = cursor_pos();
        let frontmost = self.frontmost_target();
        if let Some(run) = self.run.as_mut() {
            // The user's own input: Esc twice stops everything, other input
            // takes over while the agent acts (drive/dry-run).
            match run.client.poll_user() {
                Ok(Decision::KillAll) => {
                    let _ = run.client.release_input();
                    self.live = false;
                    self.active = false;
                    self.ptt = false;
                    if let Some(p) = &self.player {
                        p.stop();
                    }
                    drop_run = true;
                    (self.emit)(SessionEvent::Stopped { by_user: true });
                }
                Ok(Decision::Interrupt) => {
                    (self.emit)(SessionEvent::Log("user input took over".into()));
                }
                Ok(Decision::Ignore) => {}
                Err(e) => {
                    (self.emit)(SessionEvent::Error {
                        code: "client".into(),
                        message: e,
                    });
                    drop_run = true;
                }
            }
            if !drop_run {
                match run.client.pump(Duration::from_millis(3)) {
                    Ok(Some(ev)) => events.push(ev),
                    Ok(None) => {}
                    Err(e) => {
                        events.push(BrainEvent::Error(ErrorEvent {
                            code: "connection".into(),
                            message: e,
                            speech_fallback: None,
                        }));
                        drop_run = true;
                    }
                }
            }
            // A UIA event of the target arrived: re-read its tree and send the
            // table now, instead of waiting for the next 450 ms period. The
            // periodic capture below stays as the fallback; both go through
            // send_table's de-duplication, so one change is sent once.
            let mut refresh_failed = None;
            let refreshed = if (self.active || self.live) && !drop_run {
                match run.client.refresh_tick() {
                    Ok(sent) => sent,
                    Err(e) => {
                        refresh_failed = Some(e);
                        false
                    }
                }
            } else {
                false
            };
            if refreshed {
                self.last_capture_error = None;
                self.last_frame = Instant::now();
            }
            if let Some(e) = refresh_failed {
                let once = self
                    .last_capture_error
                    .is_none_or(|t| t.elapsed() >= Duration::from_secs(5));
                if once {
                    self.last_capture_error = Some(Instant::now());
                    (self.emit)(SessionEvent::Log(format!("refresh: {e}")));
                }
            }
            // Agent voice chunks from the brain are queued after the events
            // below: an interrupted reply stops the speaker first, so nothing
            // of it reaches the queue (the client already dropped its chunks).
            // Fresh frames while a task runs or Live is on.
            if (self.active || self.live) && self.last_frame.elapsed() >= FRAME_INTERVAL {
                match run.client.capture_once() {
                    Ok(_) => {
                        self.last_capture_error = None;
                    }
                    Err(e) => {
                        let once = self
                            .last_capture_error
                            .is_none_or(|t| t.elapsed() >= Duration::from_secs(5));
                        if once {
                            self.last_capture_error = Some(Instant::now());
                            (self.emit)(SessionEvent::Log(format!("capture: {e}")));
                        }
                    }
                }
                self.last_frame = Instant::now();
            }
            // client.state at about 1 Hz: pointer and held keys (the brain's
            // safety checks read it; frontmost is only the bound target).
            if self.last_state.elapsed() >= STATE_INTERVAL {
                if let Some((x, y)) = pointer {
                    let _ = run.client.send_state(Vec::new(), Point { x, y }, frontmost);
                }
                self.last_state = Instant::now();
            }
        }
        if drop_run {
            self.run = None;
            self.clear_confirms();
            self.active = false;
            self.status("waiting", "Session closed");
        }
        for ev in events {
            self.on_brain_event(ev);
        }
        // Agent voice from the brain, after the events: an interrupted reply
        // above has already silenced the speaker, and the client dropped the
        // chunks that were still in flight for it.
        if let Some(run) = self.run.as_mut() {
            let chunks = run.client.take_voice_out();
            if !chunks.is_empty() && !self.player_failed {
                if self.player.is_none() {
                    match Player::new() {
                        Ok(p) => {
                            p.set_speech_listener(self.speech.listener());
                            self.player = Some(p);
                        }
                        Err(e) => {
                            self.player_failed = true;
                            (self.emit)(SessionEvent::Log(format!("speaker: {e}")));
                        }
                    }
                }
                if let Some(p) = self.player.as_mut() {
                    for c in &chunks {
                        p.push_pcm(c);
                    }
                }
            }
        }
        // Command results after the events: the Commands event above filled
        // `cmd_lines`, so a Result always finds its line and its step.
        let mut new_results: Vec<CommandResult> = Vec::new();
        if let Some(run) = self.run.as_ref()
            && self.seen_results < run.client.results.len()
        {
            new_results = run.client.results[self.seen_results..].to_vec();
        }
        if let Some(run) = self.run.as_ref() {
            self.seen_results = run.client.results.len();
        }
        for r in new_results {
            let line = self.cmd_lines.get(&r.cmd_id).cloned();
            self.emit(SessionEvent::Result {
                cmd_id: r.cmd_id,
                line,
                ok: r.ok,
                error: r.error,
            });
        }
        self.expire_confirms();
        // Speech transitions from the player listener (`push_pcm`/`stop`
        // above) and the real capture state, both at the end so the events
        // of this tick are already in front of them.
        if let Some((playing, interrupted)) = self.speech.take() {
            self.emit(SessionEvent::SpeechState { playing, interrupted });
        }
        self.sync_capture();
    }

    fn frontmost_target(&self) -> Option<TargetBinding> {
        let name = self.cfg.as_ref().filter(|c| !c.private_app.trim().is_empty())?;
        let target = win::find_target(name.private_app.trim()).ok()?;
        // SAFETY: read-only query of the foreground window.
        let fg = unsafe { windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow() };
        let pid = win::probe::pid_of(fg);
        (win::probe::start_time(pid) == Some(target.start_time) && pid == target.pid).then_some(target)
    }

    fn on_brain_event(&mut self, ev: BrainEvent) {
        match ev {
            BrainEvent::Label(l) => {
                self.emit(SessionEvent::Label {
                    label: l.label,
                    detail: l.detail,
                });
            }
            BrainEvent::Say(s) => {
                self.emit(SessionEvent::Say(s.text));
            }
            BrainEvent::Error(e) => {
                if matches!(e.code.as_str(), "missing_key" | "dry_run_only") {
                    self.active = false;
                }
                self.emit(SessionEvent::Error {
                    code: e.code,
                    message: e.message,
                });
            }
            BrainEvent::Commands(c) => {
                let mut cmds = Vec::new();
                for cmd in &c.cmds {
                    self.cmd_lines.insert(
                        cmd.cmd_id.clone(),
                        freefall_client_core::typed::without_typed_text(&cmd.line),
                    );
                    cmds.push((
                        cmd.cmd_id.clone(),
                        freefall_client_core::typed::without_typed_text(&cmd.line),
                    ));
                    if let Some(mut d) = draw_from_line(&cmd.line) {
                        if let Some(m) = self.run.as_ref().and_then(|r| r.client.latest_mapping()) {
                            d["mapping"] = serde_json::json!({"region": m.0, "frame": m.1});
                        }
                        self.draw(d);
                    }
                }
                if !cmds.is_empty() {
                    self.emit(SessionEvent::Commands { cmds });
                }
            }
            BrainEvent::TaskUpdated(t) => {
                let id = match &t.task_id {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                };
                let notes = notes_of(t.notes.as_ref());
                if matches!(t.state.as_str(), "done" | "stopped") {
                    self.active = false;
                    self.status("waiting", if t.state == "done" { "Done" } else { "Stopped" });
                }
                let phase = phase_of_freefall(&t.state).to_string();
                self.task_phase = phase.clone();
                // Freefall's own task, revision 0 (the protocol has none).
                self.emit(SessionEvent::TaskState {
                    id: id.clone(),
                    revision: 0,
                    phase,
                    title: t.title.clone(),
                    verified_count: None,
                    total: None,
                });
                self.emit(SessionEvent::Task {
                    id,
                    state: t.state,
                    title: t.title,
                    notes,
                });
            }
            BrainEvent::ConfirmRequest(r) => {
                let wait = Duration::from_secs_f64(r.countdown_s.max(0.0)) + Duration::from_secs(1);
                self.confirms.push((r.confirm_id.clone(), Instant::now() + wait));
                self.emit(SessionEvent::Confirm {
                    confirm_id: r.confirm_id,
                    summary: r.summary,
                    countdown_s: r.countdown_s,
                });
            }
            BrainEvent::LiveState(s) => {
                if !s.on {
                    self.live = false;
                    if let Some(p) = &self.player {
                        p.stop();
                    }
                }
                self.emit(SessionEvent::Live {
                    on: s.on,
                    provider: s.provider,
                    error: s.error,
                });
            }
            BrainEvent::LiveTranscript(t) => {
                let role = match t.role {
                    freefall_protocol::brain::Speaker::User => "user",
                    freefall_protocol::brain::Speaker::Agent => "agent",
                };
                self.emit(SessionEvent::Transcript {
                    role: role.into(),
                    text: t.text,
                    is_final: t.is_final.unwrap_or(true),
                });
            }
            BrainEvent::LiveActivity(a) => {
                // The user talked over the agent: drop what the speaker has
                // not played yet. The microphone and the session stay on.
                if a.interrupted == Some(true) {
                    if let Some(p) = &self.player {
                        p.stop();
                    }
                    // The player listener also reports this; state it here so
                    // the interruption is visible even without a player.
                    self.speech.dirty.store(false, Ordering::Relaxed);
                    self.emit(SessionEvent::SpeechState {
                        playing: false,
                        interrupted: true,
                    });
                }
            }
            BrainEvent::InkDraw(d) => {
                let mut value = serde_json::to_value(&d).unwrap_or(Value::Null);
                if let Some(m) = self.run.as_ref().and_then(|r| r.client.latest_mapping()) {
                    value["mapping"] = serde_json::json!({"region": m.0, "frame": m.1});
                }
                self.draw(value);
            }
            BrainEvent::SessionCreated(_)
            | BrainEvent::AxQuery(_)
            | BrainEvent::TurnHold(_)
            | BrainEvent::TurnTranscript(_)
            | BrainEvent::RuntimeReady(_)
            | BrainEvent::RuntimeStopped(_)
            | BrainEvent::Other(_) => {}
        }
    }

    /// One drawing from the brain: emit the Manager's `Draw` (unchanged) and
    /// the overlay command UI-E consumes, from the same point (contract 9).
    /// The v1 shapes carry no annotation id, so `Upsert` carries the shape
    /// itself; a `clear` line becomes `Clear` at the worker's own sequence.
    fn draw(&mut self, value: Value) {
        let clear = value.get("shape").and_then(Value::as_str) == Some("clear");
        self.overlay_seq += 1;
        let cmd = if clear {
            OverlayCommand::Clear {
                generation: 0,
                seq: self.overlay_seq,
            }
        } else {
            OverlayCommand::Upsert(value.clone())
        };
        self.emit(SessionEvent::Draw(value));
        self.emit(SessionEvent::Overlay(cmd));
    }

    /// Close every confirmation card still on screen (a stop, a reconnect):
    /// nothing is left waiting for an answer that can no longer be used.
    fn clear_confirms(&mut self) {
        let pending: Vec<String> = self.confirms.drain(..).map(|(id, _)| id).collect();
        for id in pending {
            self.emit(SessionEvent::ConfirmDone {
                confirm_id: id,
                approved: false,
                timed_out: false,
            });
        }
    }

    /// A confirmation the user never answered is a denial (the brain also
    /// times out on its own; this answers it from the client side and
    /// closes the card).
    fn expire_confirms(&mut self) {
        let now = Instant::now();
        let mut expired = Vec::new();
        self.confirms.retain(|(id, at)| {
            if *at <= now {
                expired.push(id.clone());
                false
            } else {
                true
            }
        });
        for id in expired {
            if let Some(run) = self.run.as_mut() {
                let _ = run.client.answer_confirm(&id, false);
            }
            self.emit(SessionEvent::ConfirmDone {
                confirm_id: id,
                approved: false,
                timed_out: true,
            });
        }
    }

    fn shutdown(&mut self) {
        self.live = false;
        self.ptt = false;
        if let Some(p) = &self.player {
            p.stop();
        }
        if let Some(run) = self.run.as_mut() {
            let _ = run.client.release_input();
        }
        self.run = None;
    }
}

/// Split a command line into words, keeping quoted strings together.
fn tokens(line: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut quote: Option<char> = None;
    let mut had = false;
    for ch in line.chars() {
        match quote {
            Some(q) => {
                if ch == q {
                    quote = None;
                } else {
                    cur.push(ch);
                }
            }
            None => {
                if ch == '"' || ch == '\'' {
                    quote = Some(ch);
                    had = true;
                } else if ch.is_whitespace() || ch == ',' {
                    if !cur.is_empty() || had {
                        out.push(std::mem::take(&mut cur));
                        had = false;
                    }
                } else {
                    cur.push(ch);
                }
            }
        }
    }
    if !cur.is_empty() || had {
        out.push(cur);
    }
    out
}

/// The v1 overlay lines the brain sends to clients without the `draw`
/// capability: `point`, `circle`, `arrow`, `highlight`, `clear`. Frame
/// pixels; the overlay applies the capture mapping.
fn draw_from_line(line: &str) -> Option<Value> {
    let toks = tokens(line.trim());
    let verb = toks.first()?.to_ascii_lowercase();
    let num = |i: usize| -> Option<f64> { toks.get(i)?.parse::<f64>().ok() };
    let label = |from: usize| -> Option<String> {
        let rest: Vec<&str> = toks.iter().skip(from).map(|s| s.as_str()).collect();
        let joined = rest.join(" ").trim().to_string();
        (!joined.is_empty()).then_some(joined)
    };
    match verb.as_str() {
        "clear" => Some(serde_json::json!({"shape": "clear", "params": {}, "ttl_ms": 0})),
        "point" => {
            let (x, y) = (num(1)?, num(2)?);
            let mut params = serde_json::json!({ "x": x, "y": y });
            if let Some(l) = label(3) {
                params["label"] = serde_json::json!(l);
            }
            Some(serde_json::json!({"shape": "point", "params": params, "ttl_ms": 4500, "color": "#14b8a6"}))
        }
        "circle" => {
            let (x, y, r) = (num(1)?, num(2)?, num(3)?);
            Some(
                serde_json::json!({"shape": "circle", "params": {"x": x, "y": y, "r": r}, "ttl_ms": 6000, "color": "#3b82f6"}),
            )
        }
        "arrow" => {
            let (x1, y1, x2, y2) = (num(1)?, num(2)?, num(3)?, num(4)?);
            let mut params = serde_json::json!({"x1": x1, "y1": y1, "x2": x2, "y2": y2});
            if let Some(l) = label(5) {
                params["label"] = serde_json::json!(l);
            }
            Some(serde_json::json!({"shape": "arrow", "params": params, "ttl_ms": 6000, "color": "#3b82f6"}))
        }
        "highlight" => {
            let (x, y, w, h) = (num(1)?, num(2)?, num(3)?, num(4)?);
            Some(
                serde_json::json!({"shape": "highlight", "params": {"x": x, "y": y, "w": w, "h": h}, "ttl_ms": 6000, "color": "#3b82f6"}),
            )
        }
        _ => None,
    }
}

/// Map a Freefall `TaskUpdated.state` onto the contract phase vocabulary
/// (contract section 5). `active` is the running task; `queued`, `done` and
/// `stopped` pass through; anything else is `unknown`.
pub fn phase_of_freefall(state: &str) -> &'static str {
    match state {
        "queued" => "queued",
        "active" => "running",
        "done" => "done",
        "stopped" => "stopped",
        _ => "unknown",
    }
}

fn notes_of(notes: Option<&Value>) -> Vec<String> {
    match notes {
        Some(Value::Array(items)) => items.iter().filter_map(|v| v.as_str().map(str::to_string)).collect(),
        Some(Value::String(s)) => vec![s.clone()],
        _ => Vec::new(),
    }
}

/// Launch an app, folder or URL for the brain's `open "Name"` line. Drive
/// mode and a matching Background target reach here only after the session's
/// own mode/scope gate. ShellExecuteW returns a value above 32 on success.
fn open_with_shell(target: &str) -> Result<(), String> {
    use windows::Win32::UI::Shell::ShellExecuteW;
    use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;
    use windows::core::PCWSTR;
    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }
    let name = target.trim();
    if name.is_empty() || name.chars().any(char::is_control) {
        return Err("bad_command: open needs an app or folder name".into());
    }
    let verb = wide("open");
    let try_file = |file_name: &str| -> isize {
        let file = wide(file_name);
        // SAFETY: NUL-terminated wide strings and a valid show command.
        let result = unsafe {
            ShellExecuteW(
                None,
                PCWSTR(verb.as_ptr()),
                PCWSTR(file.as_ptr()),
                PCWSTR::null(),
                PCWSTR::null(),
                SW_SHOWNORMAL,
            )
        };
        result.0 as isize
    };
    let mut rc = try_file(name);
    // ShellExecute resolves URLs, folders and existing paths; a bare app name
    // such as "Notepad" is retried with ".exe" when it has no extension.
    if rc <= 32 && !name.contains('.') && !name.contains('\\') && !name.contains('/') && !name.contains(':') {
        rc = try_file(&format!("{name}.exe"));
    }
    if rc > 32 {
        Ok(())
    } else {
        Err(format!("bad_command: cannot open {name:?} (ShellExecute {rc})"))
    }
}

fn cursor_pos() -> Option<(f64, f64)> {
    let mut p = windows::Win32::Foundation::POINT::default();
    // SAFETY: valid out pointer; read-only query of the pointer position.
    unsafe { windows::Win32::UI::WindowsAndMessaging::GetCursorPos(&mut p).ok()? };
    Some((p.x as f64, p.y as f64))
}

/// Visible top-level apps for the Private-mode picker: executable stem and
/// window title, topmost first, one entry per executable.
pub fn list_apps() -> Vec<AppInfo> {
    let own_pid = std::process::id();
    let mut seen: Vec<AppInfo> = Vec::new();
    let mut known: HashMap<String, usize> = HashMap::new();
    for w in win::probe::raw_windows() {
        if !w.visible || w.cloaked {
            continue;
        }
        if fw::winlist::is_shell_window(&w.class) {
            continue;
        }
        let (pid, hwnd) = fw::winlist::owner(&w);
        if pid == 0 || pid == own_pid {
            continue;
        }
        let Some(path) = win::probe::image_path(pid) else {
            continue;
        };
        let Some(stem) = Path::new(&path).file_stem().and_then(|s| s.to_str()) else {
            continue;
        };
        if stem.eq_ignore_ascii_case("applicationframehost") || stem.eq_ignore_ascii_case("searchhost") {
            continue;
        }
        let key = stem.to_lowercase();
        let title = win::probe::title(hwnd);
        if let Some(&idx) = known.get(&key) {
            if seen[idx].title.is_empty() && !title.is_empty() {
                seen[idx].title = title;
            }
            continue;
        }
        let title = if title.trim().is_empty() {
            stem.to_string()
        } else {
            title
        };
        known.insert(key, seen.len());
        seen.push(AppInfo {
            exe: stem.to_string(),
            title,
        });
    }
    seen
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc::channel;

    fn emit_into() -> (Emit, std::sync::mpsc::Receiver<SessionEvent>) {
        let (tx, rx) = channel();
        let emit: Emit = Box::new(move |ev| {
            let _ = tx.send(ev);
        });
        (emit, rx)
    }

    #[test]
    fn level_throttle_is_about_fifteen_hz_and_drops_repeats() {
        let mut t = LevelThrottle::new();
        let t0 = Instant::now();
        assert_eq!(t.accept(0.30, t0), Some(0.30));
        // Inside the interval: nothing.
        assert_eq!(t.accept(0.90, t0 + Duration::from_millis(10)), None);
        // After it, a real change passes; a repeated value does not.
        assert_eq!(t.accept(0.60, t0 + Duration::from_millis(80)), Some(0.60));
        assert_eq!(t.accept(0.600, t0 + Duration::from_millis(160)), None);
        // Out of range is clamped, nonsense is dropped.
        assert_eq!(t.accept(3.0, t0 + Duration::from_millis(240)), Some(1.0));
        assert_eq!(t.accept(f32::NAN, t0 + Duration::from_millis(400)), None);
    }

    #[test]
    fn control_is_refused_until_a_capability_is_published() {
        let (emit, rx) = emit_into();
        let mut w = Worker::new(emit, SpawnHooks::default());
        w.on_task_control("t1".into(), 0, TaskOp::Pause);
        match rx.recv().unwrap() {
            SessionEvent::TaskControl {
                accepted, error, kind, ..
            } => {
                assert!(!accepted);
                assert_eq!(error.as_deref(), Some("not supported"));
                assert_eq!(kind, "pause");
            }
            other => panic!("unexpected {other:?}"),
        }
    }

    #[test]
    fn control_needs_the_current_task_and_revision() {
        let (emit, rx) = emit_into();
        let (ctl_tx, ctl_rx) = channel();
        let mut w = Worker::new(
            emit,
            SpawnHooks {
                control: Some(ctl_tx),
                stop_voice: None,
            },
        );
        w.publish_capabilities(Capabilities {
            pause: true,
            resume: true,
            revise: true,
            cancel: true,
            target_tracking: false,
        });
        w.external_task = Some(("t1".into(), 2));
        // Another task id: refused without reaching the bridge.
        w.on_task_control("t9".into(), 2, TaskOp::Pause);
        // A stale revision: refused too.
        w.on_task_control("t1".into(), 1, TaskOp::Pause);
        assert!(ctl_rx.try_recv().is_err());
        // The current pair goes through to the bridge, which answers.
        w.on_task_control(
            "t1".into(),
            2,
            TaskOp::Revise {
                instruction: "sort by date".into(),
            },
        );
        let req = ctl_rx.recv().unwrap();
        assert_eq!(req.task_id, "t1");
        assert_eq!(req.revision, 2);
        assert_eq!(req.op.kind(), "revise");
    }

    #[test]
    fn stop_speaking_silences_voice_without_stopping_the_task() {
        let (emit, rx) = emit_into();
        let (voice_tx, voice_rx) = channel();
        let mut w = Worker::new(
            emit,
            SpawnHooks {
                control: None,
                stop_voice: Some(Box::new(move || {
                    let _ = voice_tx.send(());
                })),
            },
        );
        w.active = true;
        w.stop_speaking();
        assert!(voice_rx.try_recv().is_ok(), "the voice stop hook ran");
        match rx.recv().unwrap() {
            SessionEvent::SpeechState { playing, .. } => assert!(!playing),
            other => panic!("unexpected {other:?}"),
        }
        // The task is untouched: the worker still holds its run state.
        assert!(w.active);
        // No Stopped event followed.
        assert!(rx.try_recv().is_err());
    }

    #[test]
    fn freefall_phases_map_to_the_contract_vocabulary() {
        assert_eq!(phase_of_freefall("queued"), "queued");
        assert_eq!(phase_of_freefall("active"), "running");
        assert_eq!(phase_of_freefall("done"), "done");
        assert_eq!(phase_of_freefall("stopped"), "stopped");
        assert_eq!(phase_of_freefall("something new"), "unknown");
    }

    #[test]
    fn capture_state_is_published_only_on_change() {
        let (emit, rx) = emit_into();
        let mut w = Worker::new(emit, SpawnHooks::default());
        w.sync_capture();
        assert!(matches!(
            rx.recv().unwrap(),
            SessionEvent::CaptureState { streaming: false, .. }
        ));
        w.active = true;
        w.sync_capture();
        assert!(matches!(
            rx.recv().unwrap(),
            SessionEvent::CaptureState { streaming: true, .. }
        ));
        w.sync_capture();
        assert!(rx.try_recv().is_err(), "unchanged capture emits nothing");
    }
}
