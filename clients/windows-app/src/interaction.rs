//! The floating UI's interaction state (contract sections 3 and 4).
//!
//! `UiState` in `main.rs` belongs to the Manager WebView: it mirrors whatever
//! the session worker reported. The floating shell is a different consumer
//! with stricter rules: it must survive reconnects, drop stale revisions, and
//! hide itself when there is nothing to say. That is a state machine of its
//! own, so it lives here, free of windows and I/O:
//!
//! - [`reduce_at`] folds one [`InteractionEvent`] into an [`Interaction`] and
//!   returns the [`Effect`]s the event loop has to execute (show/hide windows,
//!   talk to the worker). It only reads the clock it is handed.
//! - [`snapshot`] renders the schema_version 1 JSON the floating window, the
//!   overlay and the Manager consume.
//!
//! Nothing here may read a file, a window handle or the system clock inside
//! the reducer: that is what makes T01/T02/T03/T07 ordinary unit tests.

use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::presentation_settings::{IdleVisibility, PresentationSettings};
use crate::session::UiCommand;

/// The snapshot contract the shell and the overlay agree on.
pub const SCHEMA_VERSION: u32 = 1;
/// How long a result capsule stays before it collapses (contract 3.3).
pub const RESULT_TTL: Duration = Duration::from_secs(3);
/// A revise instruction is an intent typed by the user, bounded like `submit`.
pub const MAX_INSTRUCTION_CHARS: usize = 4000;

/// What the floating shell is showing. `QuickPanel` and `Manager` are windows
/// of their own; `Capsule` and `Icon` share one.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Surface {
    #[default]
    Hidden,
    Icon,
    Capsule,
    QuickPanel,
    Manager,
}

/// Microphone lifecycle. `Starting` shows the capsule like `Listening` does,
/// because the user is waiting for us either way.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MicState {
    #[default]
    Off,
    Starting,
    Listening,
    Unavailable,
    Error,
}

impl MicState {
    /// The mic wants the user's attention: listening or about to.
    fn wants_stage(self) -> bool {
        matches!(self, MicState::Starting | MicState::Listening)
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Speech {
    #[default]
    Silent,
    Playing,
    Interrupting,
}

/// What the screen-share feedback is doing. It never gates capture (contract
/// section 8): it only decides whether annotations are drawn.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Screen {
    #[default]
    Off,
    Authorized,
    Streaming,
    Unknown,
}

/// One task phase, covering both vocabularies the client sees: the Aivela
/// controller phases and Freefall's `TaskUpdated.state`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskPhase {
    #[default]
    Idle,
    Planning,
    Running,
    Waiting,
    NeedsApproval,
    Revising,
    Pausing,
    Paused,
    Recovering,
    Cancelling,
    Completed,
    Failed,
    Unknown,
}

impl TaskPhase {
    /// A phase that ended the task. It never regresses (contract 3.2).
    pub fn is_terminal(self) -> bool {
        matches!(self, TaskPhase::Completed | TaskPhase::Failed)
    }

    /// A phase the user should see the capsule for (contract 3.3). `Unknown`
    /// is deliberately not active: an unrecognised string must not pin the
    /// capsule on screen for ever.
    pub fn is_active(self) -> bool {
        matches!(
            self,
            TaskPhase::Planning
                | TaskPhase::Running
                | TaskPhase::Waiting
                | TaskPhase::NeedsApproval
                | TaskPhase::Revising
                | TaskPhase::Pausing
                | TaskPhase::Paused
                | TaskPhase::Recovering
                | TaskPhase::Cancelling
        )
    }
}

/// Where a task event came from. Freefall's brain has no pause/resume/revise
/// (contract 6.1), so the source decides whether the published capabilities
/// are actually usable.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskSource {
    Session,
    Aivela,
    #[default]
    None,
}

impl TaskSource {
    pub fn parse(s: &str) -> TaskSource {
        match s.trim().to_ascii_lowercase().as_str() {
            "aivela" => TaskSource::Aivela,
            "session" | "freefall" => TaskSource::Session,
            _ => TaskSource::None,
        }
    }
}

/// What the shell shows about the current task. `revision` is `None` for the
/// Freefall session vocabulary, which has no revisions.
#[derive(Clone, Debug, PartialEq)]
pub struct TaskView {
    pub id: String,
    pub revision: Option<u64>,
    pub phase: TaskPhase,
    pub title: String,
    pub verified_count: Option<u64>,
    pub total: Option<u64>,
    pub source: TaskSource,
}

/// What the worker says the controller supports right now (contract 6.1).
/// Until it publishes, nothing is controllable.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Capabilities {
    pub pause: bool,
    pub resume: bool,
    pub revise: bool,
    pub cancel: bool,
    pub target_tracking: bool,
}

impl Capabilities {
    /// Everything on: the Aivela runtime reports one capability set and the
    /// worker republishes it; this is the value a healthy controller sends.
    pub fn all() -> Capabilities {
        Capabilities {
            pause: true,
            resume: true,
            revise: true,
            cancel: true,
            target_tracking: true,
        }
    }
}

/// A confirmation waiting for the user. The card itself is owned by
/// `main.rs`; the reducer only remembers which confirmation is current.
#[derive(Clone, Debug, PartialEq)]
pub struct ConfirmView {
    pub id: String,
    pub summary: String,
    pub countdown_s: f64,
}

impl ConfirmView {
    pub fn new(id: impl Into<String>, summary: impl Into<String>, countdown_s: f64) -> ConfirmView {
        ConfirmView {
            id: id.into(),
            summary: summary.into(),
            countdown_s,
        }
    }
}

/// The desktop target an Aivela task is bound to (`status.target`).
#[derive(Clone, Debug, PartialEq)]
pub struct TargetView {
    pub label: String,
    pub valid: bool,
}

/// A short status line. `Result` is the only kind that auto-hides; errors stay
/// until something replaces them (contract 3.3).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NoticeKind {
    Result,
    Error,
    Info,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Notice {
    pub kind: NoticeKind,
    pub text: String,
    pub code: Option<String>,
}

impl Notice {
    pub fn result(text: impl Into<String>) -> Notice {
        Notice {
            kind: NoticeKind::Result,
            text: text.into(),
            code: None,
        }
    }

    pub fn error(text: impl Into<String>, code: Option<String>) -> Notice {
        Notice {
            kind: NoticeKind::Error,
            text: text.into(),
            code,
        }
    }
}

/// The status of a "what is the task doing" query. The worker turns a failed
/// query into an error notice, never into a task phase.
#[derive(Clone, Debug, PartialEq)]
pub struct Report {
    pub ok: bool,
    pub text: String,
    pub code: Option<String>,
}

/// The task-control verbs the floating UI may ask for (contract 6).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ControlKind {
    Pause,
    Resume,
    Revise,
    Cancel,
}

/// What the shell asks the event loop to do. The lead maps each variant onto a
/// window call or a worker channel; the reducer itself touches neither.
#[derive(Debug)]
pub enum Effect {
    ShowCapsule,
    HideToIcon,
    HideAll,
    ShowQuick,
    ShowManager,
    OpenConfirm,
    CloseConfirm,
    StopSpeaking,
    /// A `UiCommand` the reducer can build today (`Stop`). The task-control
    /// commands need `UiCommand::TaskControl`, which UI-D adds to `session.rs`;
    /// until then they come back as [`Effect::TaskControl`] and the lead
    /// forwards them.
    Send(UiCommand),
    TaskControl {
        task_id: String,
        revision: u64,
        kind: ControlKind,
        instruction: Option<String>,
    },
    /// Push a fresh snapshot to the WebViews.
    Refresh,
}

/// What one event did. Effects are executed by the event loop, in order.
#[derive(Debug, Default)]
pub struct Reduction {
    pub changed: bool,
    pub effects: Vec<Effect>,
}

impl Reduction {
    pub fn unchanged() -> Reduction {
        Reduction::default()
    }

    pub fn is_noop(&self) -> bool {
        !self.changed && self.effects.is_empty()
    }
}

/// Everything the reducer can be told. Ordering-sensitive variants (`Seq`,
/// `Generation`) are separate events so the lead can drop a burst of stale
/// events before translating them.
#[derive(Debug)]
pub enum InteractionEvent {
    Seq { seq: u64 },
    /// Reconnect: clears task, confirm and target.
    Generation { generation: u64 },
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
    /// Status of querying the task.
    Report(Report),
    ControlAck {
        task_id: String,
        revision: u64,
        kind: ControlKind,
        accepted: bool,
        error: Option<String>,
    },
    Notice(Notice),
    Tick(Instant),
    Open(Surface),
    Close(Surface),
    Idle,
    /// Smoothed microphone RMS, 0..1. The snapshot carries the value the lead
    /// passes to [`snapshot`]; this event only keeps the last one for
    /// [`snapshot_stored`].
    Level(f32),
}

/// The floating shell's state. Fields are private: everything a window may
/// read goes through [`snapshot`] or an accessor, so the JSON contract is the
/// only interface.
pub struct Interaction {
    settings: PresentationSettings,
    surface: Surface,
    mic: MicState,
    speech: Speech,
    screen: Screen,
    screen_scope: Option<String>,
    live_enabled: bool,
    task: Option<TaskView>,
    /// Highest task revision seen; the guard for events from another task.
    revision: Option<u64>,
    generation: u64,
    seq: u64,
    confirm: Option<ConfirmView>,
    target: Option<TargetView>,
    /// What the worker published. Read through [`Interaction::effective_capabilities`].
    capabilities: Capabilities,
    notice: Option<Notice>,
    /// Local monotonic deadline, set from an `Instant` passed to the reducer.
    auto_hide_at: Option<Instant>,
    quick_open: bool,
    manager_open: bool,
    /// The user opened the capsule explicitly (`Open`), so it stays until a
    /// `Close`: it is not a transient stage.
    manual_open: bool,
    mic_level: f32,
    /// The clock of the last `Tick`/`reduce_at`; `reduce` reuses it so no
    /// event ever reads `Instant::now()` itself.
    now: Instant,
}

impl Interaction {
    pub fn new() -> Interaction {
        Interaction::with_settings(PresentationSettings::default())
    }

    pub fn with_settings(settings: PresentationSettings) -> Interaction {
        let mut state = Interaction {
            settings,
            surface: Surface::Hidden,
            mic: MicState::Off,
            speech: Speech::Silent,
            screen: Screen::Off,
            screen_scope: None,
            live_enabled: false,
            task: None,
            revision: None,
            generation: 0,
            seq: 0,
            confirm: None,
            target: None,
            capabilities: Capabilities::default(),
            notice: None,
            auto_hide_at: None,
            quick_open: false,
            manager_open: false,
            manual_open: false,
            mic_level: 0.0,
            now: Instant::now(),
        };
        // Start settled: an `idle_visibility = icon` build must show its icon
        // before the first event, not flash hidden and then correct itself.
        state.surface = compute_surface(&state, &state.settings);
        state
    }

    /// The surface the last `reduce` settled on.
    pub fn surface(&self) -> Surface {
        self.surface
    }

    pub fn mic(&self) -> MicState {
        self.mic
    }

    pub fn task(&self) -> Option<&TaskView> {
        self.task.as_ref()
    }

    pub fn confirm(&self) -> Option<&ConfirmView> {
        self.confirm.as_ref()
    }

    pub fn settings(&self) -> &PresentationSettings {
        &self.settings
    }

    /// The last microphone level, for [`snapshot_stored`].
    pub fn mic_level(&self) -> f32 {
        self.mic_level
    }

    /// Capabilities as the UI may use them: Freefall's own task has no
    /// pause/resume/revise, whatever the worker published for Aivela (T10).
    pub fn effective_capabilities(&self) -> Capabilities {
        match self.task.as_ref().map(|t| t.source) {
            Some(TaskSource::Session) => Capabilities::default(),
            _ => self.capabilities,
        }
    }

    /// Follow a settings change (load, save, theme switch). Clears a pending
    /// result timer when the timer is switched off.
    pub fn set_settings(&mut self, settings: PresentationSettings) -> Reduction {
        let from = self.surface;
        let changed = self.settings != settings;
        if !settings.auto_hide_result {
            self.auto_hide_at = None;
        }
        self.settings = settings;
        self.settle(from, changed, Vec::new())
    }

    /// Fold an event in using the clock of the last `Tick`. Prefer
    /// [`Interaction::reduce_at`] in the event loop: it passes the loop's
    /// `Instant`.
    pub fn reduce(&mut self, ev: InteractionEvent) -> Reduction {
        let now = self.now;
        state_fold(self, ev, now)
    }

    /// Fold an event in with the clock the loop just read. This is the
    /// method form of [`reduce_at`], so a caller that owns the state does not
    /// have to write `reduce_at(&mut state, ...)`.
    pub fn reduce_at(&mut self, ev: InteractionEvent, now: Instant) -> Reduction {
        state_fold(self, ev, now)
    }

    /// How long until the pending result auto-hide fires, or `None` when no
    /// timer is armed. The loop sleeps this long and posts a `Tick`; the
    /// deadline itself stays here, so a stale sleep cannot hide a new task.
    pub fn auto_hide_left(&self, now: Instant) -> Option<Duration> {
        self.auto_hide_at.map(|at| at.saturating_duration_since(now))
    }

    /// Recompute the surface from the current fields, appending the window
    /// transition to `effects` if the surface moved, and a refresh when
    /// anything changed. The handler's own effects are kept, in order.
    fn settle(&mut self, from: Surface, mut changed: bool, mut effects: Vec<Effect>) -> Reduction {
        let to = compute_surface(self, &self.settings);
        if to != from {
            self.surface = to;
            effects.extend(surface_effects(from, to));
            changed = true;
        }
        if changed {
            effects.push(Effect::Refresh);
        }
        Reduction { changed, effects }
    }
}

impl Default for Interaction {
    fn default() -> Interaction {
        Interaction::new()
    }
}

/// Fold one event in, with the clock the caller measured. No `Instant::now()`
/// here: every deadline is `now + RESULT_TTL`, which is what makes the
/// auto-hide testable (T03).
pub fn reduce_at(state: &mut Interaction, ev: InteractionEvent, now: Instant) -> Reduction {
    state_fold(state, ev, now)
}

/// The implementation behind [`reduce_at`] and [`Interaction::reduce_at`].
fn state_fold(state: &mut Interaction, ev: InteractionEvent, now: Instant) -> Reduction {
    state.now = now;
    let from = state.surface;
    let mut changed = false;
    let mut effects: Vec<Effect> = Vec::new();

    match ev {
        InteractionEvent::Seq { seq } => {
            // Out of order or repeated: the rest of that event is dropped.
            if seq <= state.seq {
                return Reduction::unchanged();
            }
            state.seq = seq;
            changed = true;
        }
        InteractionEvent::Generation { generation } => {
            // An older generation is a late event from a closed session.
            if generation < state.generation {
                return Reduction::unchanged();
            }
            if generation > state.generation {
                state.generation = generation;
                // A new session has no task, no confirmation and no bound
                // target; the old revisions belong to the old stream too.
                let had_confirm = state.confirm.take().is_some();
                state.task = None;
                state.target = None;
                state.revision = None;
                state.notice = None;
                state.auto_hide_at = None;
                // Contract 6.1: nothing is controllable until the worker
                // publishes the new capabilities.
                state.capabilities = Capabilities::default();
                if had_confirm {
                    effects.push(Effect::CloseConfirm);
                }
                changed = true;
            }
        }
        InteractionEvent::Ptt(down) => {
            let next = if down {
                match state.mic {
                    // A missing or broken microphone stays broken.
                    MicState::Unavailable | MicState::Error => state.mic,
                    _ => MicState::Listening,
                }
            } else {
                MicState::Off
            };
            // Push to talk takes the floor: stop the assistant mid-sentence.
            if down && state.speech == Speech::Playing {
                state.speech = Speech::Interrupting;
                effects.push(Effect::StopSpeaking);
                changed = true;
            }
            if next != state.mic {
                state.mic = next;
                changed = true;
            }
        }
        InteractionEvent::Mic(mic) => {
            if mic != state.mic {
                state.mic = mic;
                changed = true;
            }
        }
        InteractionEvent::Speech(speech) => {
            if speech != state.speech {
                state.speech = speech;
                changed = true;
            }
        }
        InteractionEvent::Screen { state: screen, scope_label } => {
            if screen != state.screen {
                state.screen = screen;
                changed = true;
            }
            if scope_label != state.screen_scope {
                state.screen_scope = scope_label;
                changed = true;
            }
        }
        InteractionEvent::Live(on) => {
            if on != state.live_enabled {
                state.live_enabled = on;
                changed = true;
            }
        }
        InteractionEvent::Task(task) => {
            // Ordering (T02): an older revision, or any event for a task that
            // has already finished, is dropped before it can change anything.
            if !task_is_newer(state, &task) {
                return Reduction::unchanged();
            }
            if state.task.as_ref() == Some(&task) {
                // A repeat is not news, and must not restart the result timer.
                return Reduction::unchanged();
            }
            if let Some(rev) = task.revision {
                state.revision = Some(state.revision.map_or(rev, |held| held.max(rev)));
            }
            state.task = Some(task);
            // A new task event clears the result timer (contract 3.3).
            state.auto_hide_at = None;
            state.notice = None;
            changed = true;
        }
        InteractionEvent::TaskClosed { id, phase } => {
            let Some(task) = state.task.as_mut() else {
                return Reduction::unchanged();
            };
            if task.id != id || task.phase.is_terminal() {
                // Another task's close, or a second close of this one.
                return Reduction::unchanged();
            }
            task.phase = phase;
            let title = task.title.clone();
            changed = true;
            match phase {
                TaskPhase::Completed => {
                    let text = if title.trim().is_empty() {
                        "Done".to_string()
                    } else {
                        format!("Done: {}", title.trim())
                    };
                    state.notice = Some(Notice::result(text));
                    state.auto_hide_at = state.settings.auto_hide_result.then(|| now + RESULT_TTL);
                }
                TaskPhase::Failed => {
                    // An error is not a result: it stays until replaced.
                    state.notice = Some(Notice::error("The task failed", None));
                    state.auto_hide_at = None;
                }
                _ => {
                    state.auto_hide_at = None;
                }
            }
        }
        InteractionEvent::Confirm(confirm) => {
            if state.confirm.as_ref() == Some(&confirm) {
                return Reduction::unchanged();
            }
            let first = state.confirm.as_ref().map(|held| held.id != confirm.id).unwrap_or(true);
            state.confirm = Some(confirm);
            if first {
                effects.push(Effect::OpenConfirm);
            }
            changed = true;
        }
        InteractionEvent::ConfirmClosed { id } => {
            // Only the confirmation we hold may be closed (contract 3.2).
            if state.confirm.as_ref().is_none_or(|held| held.id != id) {
                return Reduction::unchanged();
            }
            state.confirm = None;
            effects.push(Effect::CloseConfirm);
            changed = true;
        }
        InteractionEvent::Target(target) => {
            if state.target.as_ref() != Some(&target) {
                state.target = Some(target);
                changed = true;
            }
        }
        InteractionEvent::Report(report) => {
            let notice = if report.ok {
                Notice {
                    kind: NoticeKind::Info,
                    text: report.text,
                    code: report.code,
                }
            } else {
                Notice {
                    kind: NoticeKind::Error,
                    text: report.text,
                    code: report.code,
                }
            };
            if state.notice.as_ref() == Some(&notice) {
                return Reduction::unchanged();
            }
            state.notice = Some(notice);
            state.auto_hide_at = None;
            changed = true;
        }
        InteractionEvent::ControlAck {
            task_id,
            revision,
            kind: _,
            accepted,
            error,
        } => {
            let current = state
                .task
                .as_ref()
                .is_some_and(|task| task.id == task_id && task.revision == Some(revision));
            if !current {
                // The answer belongs to a task this shell no longer shows.
                return Reduction::unchanged();
            }
            if !accepted {
                let text = error.unwrap_or_else(|| "The controller refused that action".to_string());
                state.notice = Some(Notice::error(text, None));
                state.auto_hide_at = None;
                changed = true;
            }
            // `accepted` only means the controller was called; the phase event
            // that follows is what moves the capsule.
        }
        InteractionEvent::Notice(notice) => {
            if state.notice.as_ref() == Some(&notice) {
                return Reduction::unchanged();
            }
            // Only a result auto-hides; errors and information do not.
            let schedule = notice.kind == NoticeKind::Result && state.settings.auto_hide_result;
            state.notice = Some(notice);
            state.auto_hide_at = schedule.then(|| now + RESULT_TTL);
            changed = true;
        }
        InteractionEvent::Tick(now) => {
            if let Some(at) = state.auto_hide_at
                && now >= at
            {
                state.auto_hide_at = None;
                if state.notice.as_ref().is_some_and(|n| n.kind == NoticeKind::Result) {
                    state.notice = None;
                }
                changed = true;
            }
        }
        InteractionEvent::Open(surface) => {
            let before = (state.quick_open, state.manager_open, state.manual_open);
            match surface {
                Surface::Capsule => state.manual_open = true,
                Surface::QuickPanel => state.quick_open = true,
                Surface::Manager => state.manager_open = true,
                // Collapse: an icon is the absence of an open surface.
                Surface::Icon | Surface::Hidden => {
                    state.manual_open = false;
                    state.quick_open = false;
                    state.manager_open = false;
                }
            }
            if before != (state.quick_open, state.manager_open, state.manual_open) {
                changed = true;
            }
        }
        InteractionEvent::Close(surface) => {
            let before = (state.quick_open, state.manager_open, state.manual_open);
            match surface {
                Surface::Capsule => state.manual_open = false,
                Surface::QuickPanel => state.quick_open = false,
                Surface::Manager => state.manager_open = false,
                Surface::Icon | Surface::Hidden => {
                    state.manual_open = false;
                    state.quick_open = false;
                    state.manager_open = false;
                }
            }
            if before != (state.quick_open, state.manager_open, state.manual_open) {
                changed = true;
            }
        }
        InteractionEvent::Idle => {
            // The user walked away: drop transient things only. A task or an
            // open Manager stays where it is.
            let had = state.manual_open || state.quick_open || state.notice.is_some();
            state.manual_open = false;
            state.quick_open = false;
            state.notice = None;
            state.auto_hide_at = None;
            if had {
                changed = true;
            }
        }
        InteractionEvent::Level(level) => {
            let level = smoothed(level);
            if level != state.mic_level {
                state.mic_level = level;
                changed = true;
            }
        }
    }

    state.settle(from, changed, effects)
}

/// Plain `reduce`, using the clock of the last tick. Kept for call sites that
/// do not care about time.
pub fn reduce(state: &mut Interaction, ev: InteractionEvent) -> Reduction {
    state.reduce(ev)
}

/// The surface policy of contract 3.3, as a pure function.
///
/// Precedence matters: a pending confirmation wins over everything (the card
/// must never be hidden by a timer), an explicitly opened panel wins over the
/// microphone, and the result capsule outlives the task only until the timer.
pub fn compute_surface(state: &Interaction, settings: &PresentationSettings) -> Surface {
    if state.confirm.is_some() {
        return Surface::Capsule;
    }
    if state.quick_open {
        return Surface::QuickPanel;
    }
    if state.manager_open {
        return Surface::Manager;
    }
    if state.manual_open {
        return Surface::Capsule;
    }
    if state.mic.wants_stage()
        || state.live_enabled
        || state.screen == Screen::Streaming
        || state.task.as_ref().is_some_and(|task| task.phase.is_active())
    {
        return Surface::Capsule;
    }
    // A notice holds the capsule while it concerns the user. A result does so
    // until its three second timer fires, or for as long as it is not
    // replaced when `auto_hide_result` is off; an error stays until it is
    // replaced ("errors never auto-hide", contract 3.3); plain information
    // does not pin the shell on its own.
    match state.notice.as_ref().map(|n| n.kind) {
        Some(NoticeKind::Result) if state.auto_hide_at.is_some() || !settings.auto_hide_result => {
            return Surface::Capsule;
        }
        Some(NoticeKind::Error) => return Surface::Capsule,
        _ => {}
    }
    match settings.idle_visibility {
        IdleVisibility::Icon => Surface::Icon,
        IdleVisibility::Hidden | IdleVisibility::Unknown => Surface::Hidden,
    }
}

fn surface_effects(from: Surface, to: Surface) -> Vec<Effect> {
    if from == to {
        return Vec::new();
    }
    match to {
        Surface::Capsule => vec![Effect::ShowCapsule],
        Surface::Icon => vec![Effect::HideToIcon],
        Surface::Hidden => vec![Effect::HideAll],
        Surface::QuickPanel => vec![Effect::ShowQuick],
        Surface::Manager => vec![Effect::ShowManager],
    }
}

/// Ordering rule for task events (contract 3.2).
///
/// Same task: a lower revision, or anything at all once a revision is
/// terminal, is stale. A different task: the revision still guards against an
/// old task's event arriving after a newer one.
fn task_is_newer(state: &Interaction, task: &TaskView) -> bool {
    let Some(current) = state.task.as_ref() else {
        return match (task.revision, state.revision) {
            (Some(rev), Some(held)) => rev >= held,
            _ => true,
        };
    };
    if current.id == task.id {
        match (current.revision, task.revision) {
            (Some(held), Some(rev)) if rev < held => false,
            (Some(held), Some(rev)) if rev == held && current.phase.is_terminal() => false,
            _ => true,
        }
    } else {
        match (task.revision, state.revision) {
            (Some(rev), Some(held)) => rev >= held,
            _ => true,
        }
    }
}

/// Validate a task-control intent from the floating window (T07).
///
/// The JS names the task and revision it saw in the snapshot; the shell
/// re-checks the capability, the id, the revision and whether the phase can
/// take that verb. A refusal is a `String` the lead shows or drops.
pub fn control_allowed(
    state: &Interaction,
    task_id: &str,
    revision: u64,
    kind: ControlKind,
) -> Result<Effect, String> {
    let caps = state.effective_capabilities();
    let allowed = match kind {
        ControlKind::Pause => caps.pause,
        ControlKind::Resume => caps.resume,
        ControlKind::Revise => caps.revise,
        ControlKind::Cancel => caps.cancel,
    };
    if !allowed {
        return Err(format!("{kind:?} is not available for this task"));
    }
    let task = state.task.as_ref().ok_or("there is no task to control")?;
    // T07: the JS may only name the task the shell is showing, at the exact
    // revision the snapshot carried. Anything else is a forged or stale intent.
    if task.id != task_id {
        return Err("the request names a task that is not the current one".to_string());
    }
    match task.revision {
        Some(held) if held == revision => {}
        Some(held) if revision < held => return Err("the request is for a stale revision".to_string()),
        Some(_) => return Err("the request is for an unknown revision".to_string()),
        None => return Err("the task has no revision to control".to_string()),
    }
    if task.phase.is_terminal() {
        return Err("the task has already finished".to_string());
    }
    let wrong_phase = match kind {
        ControlKind::Pause => matches!(task.phase, TaskPhase::Pausing | TaskPhase::Paused | TaskPhase::Cancelling),
        ControlKind::Resume => task.phase != TaskPhase::Paused,
        ControlKind::Revise => matches!(task.phase, TaskPhase::Pausing | TaskPhase::Cancelling),
        ControlKind::Cancel => task.phase == TaskPhase::Cancelling,
    };
    if wrong_phase {
        return Err(format!("the task cannot {kind:?} while it is {}", phase_name(task.phase)));
    }
    Ok(Effect::TaskControl {
        task_id: task_id.to_string(),
        revision,
        kind,
        instruction: None,
    })
}

/// `revise` carries text the user typed; validate it like `submit` does, then
/// hand back the same effect with the instruction attached.
pub fn revise_allowed(
    state: &Interaction,
    task_id: &str,
    revision: u64,
    instruction: &str,
) -> Result<Effect, String> {
    let effect = control_allowed(state, task_id, revision, ControlKind::Revise)?;
    let text = instruction.trim();
    if text.is_empty() {
        return Err("the revision instruction is empty".to_string());
    }
    if text.chars().count() > MAX_INSTRUCTION_CHARS {
        return Err(format!("the revision instruction is longer than {MAX_INSTRUCTION_CHARS} characters"));
    }
    Ok(match effect {
        Effect::TaskControl {
            task_id,
            revision,
            kind,
            ..
        } => Effect::TaskControl {
            task_id,
            revision,
            kind,
            instruction: Some(text.to_string()),
        },
        other => other,
    })
}

/// Publish the capabilities the worker negotiated (contract 6.1).
pub fn set_capabilities(state: &mut Interaction, capabilities: Capabilities) -> Reduction {
    if state.capabilities == capabilities {
        return Reduction::unchanged();
    }
    state.capabilities = capabilities;
    Reduction {
        changed: true,
        effects: vec![Effect::Refresh],
    }
}

/// Render schema_version 1 (contract section 4). `mic_level` is passed in
/// because the audio tap is the lead's; it is clamped and rounded so the JSON
/// does not churn on noise.
pub fn snapshot(state: &Interaction, settings: &PresentationSettings, mic_level: f32) -> Value {
    let caps = state.effective_capabilities();
    let task = state.task.as_ref().map(|task| {
        json!({
            "id": task.id,
            "revision": task.revision,
            "phase": task.phase,
            "title": task.title,
            "verified_count": task.verified_count,
            "total": task.total,
            "source": task.source,
        })
    });
    let target = state
        .target
        .as_ref()
        .map(|target| json!({"label": target.label, "valid": target.valid}));
    let notice = state
        .notice
        .as_ref()
        .map(|notice| json!({"kind": notice.kind, "text": notice.text, "code": notice.code}));
    json!({
        "schema_version": SCHEMA_VERSION,
        "generation": state.generation,
        "seq": state.seq,
        "surface": compute_surface(state, settings),
        "mic": state.mic,
        "speech": state.speech,
        "screen": {"state": state.screen, "scope_label": state.screen_scope},
        "live_enabled": state.live_enabled,
        "task": task,
        "target": target,
        "capabilities": {
            "pause": caps.pause,
            "resume": caps.resume,
            "revise": caps.revise,
            "cancel": caps.cancel,
            "target_tracking": caps.target_tracking,
        },
        "confirmation_pending": state.confirm.is_some(),
        "notice": notice,
        "mic_level": level_value(mic_level),
    })
}

/// The snapshot with the level remembered from `Level` events.
pub fn snapshot_stored(state: &Interaction, settings: &PresentationSettings) -> Value {
    snapshot(state, settings, state.mic_level)
}

fn smoothed(level: f32) -> f32 {
    level_value(level) as f32
}

/// The level as JSON. Rounded at three decimals as `f64` so the serialised
/// value is `0.35`, not the `f32` widening `0.3499999940395355`.
fn level_value(level: f32) -> f64 {
    let level = if level.is_finite() { level as f64 } else { 0.0 };
    (level.clamp(0.0, 1.0) * 1000.0).round() / 1000.0
}

fn phase_name(phase: TaskPhase) -> &'static str {
    match phase {
        TaskPhase::Idle => "idle",
        TaskPhase::Planning => "planning",
        TaskPhase::Running => "running",
        TaskPhase::Waiting => "waiting",
        TaskPhase::NeedsApproval => "waiting for approval",
        TaskPhase::Revising => "revising",
        TaskPhase::Pausing => "pausing",
        TaskPhase::Paused => "paused",
        TaskPhase::Recovering => "recovering",
        TaskPhase::Cancelling => "cancelling",
        TaskPhase::Completed => "completed",
        TaskPhase::Failed => "failed",
        TaskPhase::Unknown => "in an unknown state",
    }
}

/// Map one phase string from either vocabulary onto [`TaskPhase`].
///
/// Aivela: `running`, `pausing`, `paused`, `updating`, `cancelled`, `stopped`,
/// `done`, `failed`, `unknown`.
/// Freefall `TaskUpdated.state`: `queued`, `active`, `done`, `stopped`.
///
/// `stopped` and `cancelled` map to [`TaskPhase::Idle`] rather than a terminal
/// phase on purpose: the frozen phase list has no "cancelled", and a user stop
/// must not raise a result capsule or an error (contract 3.3). `queued` is
/// waiting in the queue, which is still work the user is owed.
pub fn phase_from_str(phase: &str) -> TaskPhase {
    let normalised = phase.trim().to_ascii_lowercase().replace(['-', ' '], "_");
    match normalised.as_str() {
        "idle" => TaskPhase::Idle,
        "planning" | "plan" => TaskPhase::Planning,
        "running" | "active" | "executing" => TaskPhase::Running,
        "waiting" | "awaiting" | "queued" => TaskPhase::Waiting,
        "needs_approval" | "approval" | "awaiting_approval" => TaskPhase::NeedsApproval,
        "updating" | "revising" => TaskPhase::Revising,
        "pausing" => TaskPhase::Pausing,
        "paused" => TaskPhase::Paused,
        "recovering" => TaskPhase::Recovering,
        "cancelling" | "canceling" => TaskPhase::Cancelling,
        "done" | "completed" | "complete" => TaskPhase::Completed,
        "failed" | "error" => TaskPhase::Failed,
        "stopped" | "cancelled" | "canceled" | "aborted" => TaskPhase::Idle,
        _ => TaskPhase::Unknown,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::presentation_settings::IdleVisibility;
    use serde_json::json;

    fn at(ms: u64) -> Instant {
        // One fixed origin per test: deadlines are relative, never absolute.
        Instant::now() + Duration::from_millis(ms)
    }

    fn task(id: &str, revision: Option<u64>, phase: TaskPhase) -> TaskView {
        TaskView {
            id: id.into(),
            revision,
            phase,
            title: "Fill the list".into(),
            verified_count: None,
            total: None,
            source: TaskSource::Aivela,
        }
    }

    fn surfaced(state: &Interaction, settings: &PresentationSettings) -> &'static str {
        match compute_surface(state, settings) {
            Surface::Hidden => "hidden",
            Surface::Icon => "icon",
            Surface::Capsule => "capsule",
            Surface::QuickPanel => "quick_panel",
            Surface::Manager => "manager",
        }
    }

    /// T01: the two tracks (microphone, task) run at once, and speech does not
    /// stop a paused task.
    #[test]
    fn listening_and_running_coexist() {
        let settings = PresentationSettings::default();
        let mut state = Interaction::new();
        state.reduce(InteractionEvent::Mic(MicState::Listening));
        state.reduce(InteractionEvent::Task(task("task-1", Some(1), TaskPhase::Running)));

        let snap = snapshot(&state, &settings, 0.0);
        assert_eq!(snap["mic"], "listening");
        assert_eq!(snap["task"]["phase"], "running");
        assert_eq!(snap["surface"], "capsule");
        assert_eq!(snap["schema_version"], 1);

        // The assistant starts talking while the task is paused: both states
        // survive, because they are separate tracks.
        state.reduce(InteractionEvent::Speech(Speech::Playing));
        state.reduce(InteractionEvent::Task(task("task-1", Some(2), TaskPhase::Paused)));
        let snap = snapshot(&state, &settings, 0.0);
        assert_eq!(snap["speech"], "playing");
        assert_eq!(snap["mic"], "listening");
        assert_eq!(snap["task"]["phase"], "paused");
        assert_eq!(snap["task"]["revision"], 2);
        assert_eq!(surfaced(&state, &settings), "capsule", "paused still holds the capsule");
    }

    /// T02: stale generations, revisions and sequence numbers are dropped, and
    /// a terminal phase never regresses.
    #[test]
    fn ordering_rules_drop_stale_events() {
        let mut state = Interaction::new();
        assert!(state.reduce(InteractionEvent::Generation { generation: 12 }).changed);

        // A seq we already passed is dropped and does not move the held one.
        assert!(state.reduce(InteractionEvent::Seq { seq: 10 }).changed);
        assert!(state.reduce(InteractionEvent::Seq { seq: 9 }).is_noop());
        assert_eq!(snapshot(&state, &PresentationSettings::default(), 0.0)["seq"], 10);

        // An older generation drops the whole event: the task survives.
        state.reduce(InteractionEvent::Task(task("task-1", Some(5), TaskPhase::Running)));
        assert!(state.reduce(InteractionEvent::Generation { generation: 11 }).is_noop());
        assert!(state.task().is_some());

        // An older revision is dropped, an equal one is accepted once.
        assert!(state.reduce(InteractionEvent::Task(task("task-1", Some(6), TaskPhase::Waiting))).changed);
        assert!(state.reduce(InteractionEvent::Task(task("task-1", Some(4), TaskPhase::Running))).is_noop());
        assert_eq!(state.task().unwrap().revision, Some(6));

        // A terminal phase is accepted once and never regresses.
        assert!(
            state
                .reduce(InteractionEvent::Task(task("task-1", Some(7), TaskPhase::Completed)))
                .changed
        );
        assert!(state.reduce(InteractionEvent::Task(task("task-1", Some(7), TaskPhase::Running))).is_noop());
        assert!(state.reduce(InteractionEvent::Task(task("task-1", Some(7), TaskPhase::Completed))).is_noop());
        assert_eq!(state.task().unwrap().phase, TaskPhase::Completed);
    }

    /// T02, confirmation half: only the confirmation we hold can be closed.
    #[test]
    fn confirm_closed_must_match_the_held_id() {
        let mut state = Interaction::new();
        let opened = state.reduce(InteractionEvent::Confirm(ConfirmView::new("c-2", "Write 3 rows", 20.0)));
        assert!(opened.changed);
        assert!(opened.effects.iter().any(|e| matches!(e, Effect::OpenConfirm)));
        assert_eq!(state.surface(), Surface::Capsule, "a confirmation holds the capsule");
        assert!(state.reduce(InteractionEvent::ConfirmClosed { id: "c-1".into() }).is_noop());
        assert!(state.confirm().is_some());
        let closed = state.reduce(InteractionEvent::ConfirmClosed { id: "c-2".into() });
        assert!(closed.changed);
        assert!(state.confirm().is_none());
    }

    /// T03: the surface policy and the three second result timer.
    #[test]
    fn surface_policy_and_auto_hide() {
        let settings = PresentationSettings::default();
        let mut icon = settings.clone();
        icon.idle_visibility = IdleVisibility::Icon;
        let mut state = Interaction::new();
        let t0 = at(0);

        // Idle: hidden by default, icon when asked.
        assert_eq!(state.surface(), Surface::Hidden);
        assert_eq!(surfaced(&state, &settings), "hidden");
        assert_eq!(surfaced(&state, &icon), "icon");

        // Work in progress holds the capsule, even in icon mode.
        state.reduce_at(InteractionEvent::Task(task("task-1", Some(1), TaskPhase::Running)), t0);
        assert_eq!(surfaced(&state, &icon), "capsule");

        // A result keeps the capsule on screen for three seconds, then hides.
        let closed = state.reduce_at(
            InteractionEvent::TaskClosed {
                id: "task-1".into(),
                phase: TaskPhase::Completed,
            },
            t0,
        );
        assert!(closed.changed);
        let snap = snapshot(&state, &settings, 0.0);
        assert_eq!(snap["surface"], "capsule");
        assert_eq!(snap["notice"]["kind"], "result");
        assert_eq!(snap["notice"]["text"], "Done: Fill the list");

        let early = state.reduce_at(InteractionEvent::Tick(t0 + Duration::from_millis(2999)), t0 + Duration::from_millis(2999));
        assert!(early.is_noop(), "the timer has not fired yet");
        assert_eq!(surfaced(&state, &settings), "capsule");

        let t3 = t0 + RESULT_TTL;
        let fired = state.reduce_at(InteractionEvent::Tick(t3), t3);
        assert!(fired.changed);
        assert!(fired.effects.iter().any(|e| matches!(e, Effect::HideAll)));
        assert_eq!(surfaced(&state, &settings), "hidden");
        assert!(snapshot(&state, &settings, 0.0)["notice"].is_null());

        // A manual open is not a transient stage: it stays.
        state.reduce_at(InteractionEvent::Open(Surface::Capsule), t3);
        assert_eq!(surfaced(&state, &settings), "capsule");
        let later = t3 + Duration::from_secs(30);
        state.reduce_at(InteractionEvent::Tick(later), later);
        assert_eq!(surfaced(&state, &settings), "capsule", "manual open stays");
        state.reduce_at(InteractionEvent::Close(Surface::Capsule), later);
        assert_eq!(surfaced(&state, &settings), "hidden");
    }

    /// T03, negative half: errors, paused and needs-approval never schedule a
    /// hide, and `auto_hide_result = false` switches the timer off.
    #[test]
    fn errors_and_paused_never_auto_hide() {
        let settings = PresentationSettings::default();
        let mut state = Interaction::new();
        let t0 = at(0);
        state.reduce_at(
            InteractionEvent::Task(task("task-1", Some(1), TaskPhase::NeedsApproval)),
            t0,
        );
        let t3 = t0 + RESULT_TTL;
        state.reduce_at(InteractionEvent::Tick(t3), t3);
        assert_eq!(surfaced(&state, &settings), "capsule", "needs-approval stays");

        let closed = state.reduce_at(
            InteractionEvent::TaskClosed {
                id: "task-1".into(),
                phase: TaskPhase::Failed,
            },
            t3,
        );
        assert!(closed.changed);
        state.reduce_at(InteractionEvent::Tick(t3 + Duration::from_secs(60)), t3 + Duration::from_secs(60));
        assert_eq!(surfaced(&state, &settings), "capsule", "an error stays until replaced");

        // With the timer off a result stays too. The reducer reads the
        // settings it holds, so the shell follows them through `set_settings`.
        let mut quiet = settings.clone();
        quiet.auto_hide_result = false;
        let mut state = Interaction::with_settings(quiet.clone());
        state.reduce_at(InteractionEvent::Task(task("task-1", Some(1), TaskPhase::Running)), t0);
        state.reduce_at(
            InteractionEvent::TaskClosed {
                id: "task-1".into(),
                phase: TaskPhase::Completed,
            },
            t0,
        );
        state.reduce_at(InteractionEvent::Tick(t3), t3);
        assert_eq!(surfaced(&state, &quiet), "capsule");
    }

    /// T07: the capability and id/revision check in front of every control
    /// intent from the floating window.
    #[test]
    fn control_requires_capability_and_the_current_revision() {
        let mut state = Interaction::new();
        state.reduce(InteractionEvent::Task(task("task-1", Some(2), TaskPhase::Running)));

        // Nothing is controllable until the worker publishes capabilities.
        assert!(control_allowed(&state, "task-1", 2, ControlKind::Pause).is_err());

        set_capabilities(&mut state, Capabilities::all());
        let allowed = control_allowed(&state, "task-1", 2, ControlKind::Pause).unwrap();
        match allowed {
            Effect::TaskControl {
                task_id,
                revision,
                kind,
                instruction,
            } => {
                assert_eq!(task_id, "task-1");
                assert_eq!(revision, 2);
                assert_eq!(kind, ControlKind::Pause);
                assert!(instruction.is_none());
            }
            other => panic!("unexpected effect {other:?}"),
        }

        // A different task id, a stale revision and an unknown phase all fail.
        assert!(control_allowed(&state, "task-2", 2, ControlKind::Pause).is_err());
        assert!(control_allowed(&state, "task-1", 1, ControlKind::Pause).is_err());
        assert!(control_allowed(&state, "task-1", 2, ControlKind::Resume).is_err());

        // Paused resumes, and revise needs text.
        state.reduce(InteractionEvent::Task(task("task-1", Some(3), TaskPhase::Paused)));
        assert!(control_allowed(&state, "task-1", 3, ControlKind::Resume).is_ok());
        assert!(revise_allowed(&state, "task-1", 3, "   ").is_err());
        assert!(revise_allowed(&state, "task-1", 3, "add a totals row").is_ok());

        // A finished task is no longer controllable.
        state.reduce(InteractionEvent::Task(task("task-1", Some(4), TaskPhase::Completed)));
        assert!(control_allowed(&state, "task-1", 4, ControlKind::Cancel).is_err());
    }

    /// T10: Freefall's own task offers Stop, never pause/resume/revise, even
    /// if the capabilities were published for Aivela.
    #[test]
    fn freefall_tasks_have_no_task_control() {
        let mut state = Interaction::new();
        set_capabilities(&mut state, Capabilities::all());
        let mut t = task("task-9", None, TaskPhase::Running);
        t.source = TaskSource::Session;
        state.reduce(InteractionEvent::Task(t));
        assert_eq!(state.effective_capabilities(), Capabilities::default());
        assert!(control_allowed(&state, "task-9", 0, ControlKind::Pause).is_err());
        let snap = snapshot(&state, &PresentationSettings::default(), 0.0);
        assert_eq!(snap["capabilities"]["pause"], false);
        assert_eq!(snap["task"]["source"], "session");
    }

    /// Both task vocabularies map, unknown strings stay unknown.
    #[test]
    fn both_phase_vocabularies_map() {
        for (text, phase) in [
            ("running", TaskPhase::Running),
            ("active", TaskPhase::Running),
            ("pausing", TaskPhase::Pausing),
            ("paused", TaskPhase::Paused),
            ("updating", TaskPhase::Revising),
            ("queued", TaskPhase::Waiting),
            ("waiting", TaskPhase::Waiting),
            ("needs-approval", TaskPhase::NeedsApproval),
            ("done", TaskPhase::Completed),
            ("failed", TaskPhase::Failed),
            ("stopped", TaskPhase::Idle),
            ("who knows", TaskPhase::Unknown),
        ] {
            assert_eq!(phase_from_str(text), phase, "phase {text:?}");
        }
        assert!(TaskPhase::Completed.is_terminal());
        assert!(!TaskPhase::Idle.is_active());
        assert!(TaskPhase::Paused.is_active());
    }

    /// The snapshot carries exactly the contract's keys and nothing private.
    #[test]
    fn snapshot_shape_matches_the_contract() {
        let settings = PresentationSettings::default();
        let mut state = Interaction::new();
        let t0 = at(0);
        state.reduce_at(InteractionEvent::Generation { generation: 12 }, t0);
        state.reduce_at(InteractionEvent::Seq { seq: 37 }, t0);
        state.reduce_at(
            InteractionEvent::Mic(MicState::Listening),
            t0,
        );
        let mut view = task("task-1", Some(2), TaskPhase::Running);
        view.verified_count = Some(3);
        state.reduce_at(InteractionEvent::Task(view), t0);
        state.reduce_at(InteractionEvent::Live(true), t0);
        state.reduce_at(
            InteractionEvent::Screen {
                state: Screen::Streaming,
                scope_label: Some("Selected window".into()),
            },
            t0,
        );
        state.reduce_at(
            InteractionEvent::Target(TargetView {
                label: "list.xlsx".into(),
                valid: true,
            }),
            t0,
        );
        set_capabilities(&mut state, Capabilities::all());
        state.reduce_at(InteractionEvent::Notice(Notice::result("Done: 5 rows")), t0);

        let snap = snapshot(&state, &settings, 0.35);
        assert_eq!(
            snap,
            json!({
                "schema_version": 1,
                "generation": 12,
                "seq": 37,
                "surface": "capsule",
                "mic": "listening",
                "speech": "silent",
                "screen": {"state": "streaming", "scope_label": "Selected window"},
                "live_enabled": true,
                "task": {"id": "task-1", "revision": 2, "phase": "running",
                         "title": "Fill the list", "verified_count": 3, "total": null,
                         "source": "aivela"},
                "target": {"label": "list.xlsx", "valid": true},
                "capabilities": {"pause": true, "resume": true, "revise": true,
                                 "cancel": true, "target_tracking": true},
                "confirmation_pending": false,
                "notice": {"kind": "result", "text": "Done: 5 rows", "code": null},
                "mic_level": 0.35,
            })
        );
        // No keys, prompts, tokens or screenshots may ever ride along.
        assert_eq!(snap.as_object().unwrap().len(), 14);
    }

    #[test]
    fn reconnect_clears_the_stream_state() {
        let settings = PresentationSettings::default();
        let mut state = Interaction::new();
        state.reduce(InteractionEvent::Generation { generation: 3 });
        state.reduce(InteractionEvent::Task(task("task-1", Some(4), TaskPhase::Running)));
        state.reduce(InteractionEvent::Confirm(ConfirmView::new("c-1", "Do it", 10.0)));
        state.reduce(InteractionEvent::Target(TargetView {
            label: "list.xlsx".into(),
            valid: true,
        }));
        set_capabilities(&mut state, Capabilities::all());

        let r = state.reduce(InteractionEvent::Generation { generation: 4 });
        assert!(r.changed);
        assert!(r.effects.iter().any(|e| matches!(e, Effect::CloseConfirm)));
        let snap = snapshot(&state, &settings, 0.0);
        assert!(snap["task"].is_null());
        assert!(snap["target"].is_null());
        assert!(!snap["confirmation_pending"].as_bool().unwrap());
        assert_eq!(snap["generation"], 4);
    }
}
