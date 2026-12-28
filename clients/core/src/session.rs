//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults are the safe ones: dry-run mode (plan, post nothing), full-screen
//! capture unless the user picks Private mode, confirmations denied by a
//! client without UI, Esc twice stops everything.

use std::collections::VecDeque;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::backend::{AxAction, Backends};
use crate::clock;
use crate::lines::{self, Line};
use crate::media::{self, MediaKind};
use crate::owner;
use crate::plan::{self, Mapping};
use crate::privacy::{self, AxNode, CaptureScope, FrameGuard, TargetBinding};
use crate::protocol::brain::AxFocus;
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent};
use crate::transport::{Incoming, Transport};
use crate::typed::without_typed_text;

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "freefall-windows/0.2".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub drive_consent: bool,
    pub confirm: ConfirmPolicy,
    /// `platform` in session.create (macos, windows, linux): the brain plans
    /// ctrl shortcuts on Windows and Linux. From the client name by default.
    pub platform: Option<String>,
    /// The token the launcher started the brain with. Set: `start` sends
    /// the owner proof and fails unless the brain proves the same token, so
    /// nothing is captured for a program that only holds the port.
    pub owner_token: Option<String>,
    /// Extra `capabilities` for `session.create` beyond `ax.query` and
    /// `ax.elements` (for example `voice.out` and `live` from the desktop app).
    pub extra_capabilities: Vec<String>,
    /// Black out password manager windows in every frame (on by default;
    /// `--show-password-managers` turns it off).
    pub hide_password_managers: bool,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::DryRun,
            scope: CaptureScope::FullScreen { display: 1 },
            drive_consent: false,
            confirm: ConfirmPolicy::Deny,
            platform: platform_of(client_name).map(str::to_string),
            owner_token: None,
            extra_capabilities: Vec::new(),
            hide_password_managers: true,
        }
    }
}

/// `start` with an owner token, when the brain did not prove it holds it.
pub const NOT_OURS: &str = "brain not verified: the program at the brain's address did not prove it is the brain \
     this launch started, so nothing was sent. Another program may hold the port; close Freefall and start it again";

/// The brain's close reason when it serves only the app that started it
/// (in the brain's server/__init__.py).
const OWNER_ONLY_REASON: &str = "serves only the app that started it";

/// Said instead of a bare close when another Freefall's brain holds the port.
pub const ANOTHER_FREEFALL: &str = "another Freefall is running, and its brain serves only the Freefall that started it, \
     so this run sent nothing. Close that Freefall first (on Windows, the \"Freefall brain\" window on the taskbar), \
     then start Freefall again";

fn closed(reason: Option<String>) -> String {
    match reason {
        Some(r) => format!("brain closed the session: {r}"),
        None => "brain closed the session".into(),
    }
}

/// A session refused because another Freefall started the brain gets the
/// plain words; any other error stays as it is.
fn another_freefall(error: String) -> String {
    if error.contains(OWNER_ONLY_REASON) {
        ANOTHER_FREEFALL.into()
    } else {
        error
    }
}

/// Drains the user's input since the last call (the OS monitor).
pub type UserMonitor = Box<dyn FnMut() -> Vec<UserEvent>>;

/// A key name as the planner reads it: Return or Space, under any alias.
fn submit_key(key: &str) -> Option<&'static str> {
    match key {
        "return" | "enter" | "ret" | "↩" => Some("return"),
        "space" | "spacebar" => Some("space"),
        _ => None,
    }
}

/// Lines whose keys go into the focused field: typing, Return with any
/// modifiers (Ctrl+Return can submit a form), Space with Shift at most
/// (Ctrl+Space and Win+Space are shortcuts), pressed or held.
fn into_focused_field(line: &Line) -> bool {
    match line {
        Line::Type { .. } => true,
        Line::Press { keys } => {
            keys.iter().any(|k| submit_key(k) == Some("return"))
                || (keys.iter().any(|k| submit_key(k) == Some("space"))
                    && keys.iter().all(|k| submit_key(k) == Some("space") || k == "shift"))
        }
        Line::Hold { key } => submit_key(key).is_some(),
        _ => false,
    }
}

/// Typed text that leaves the field (Tab, backtab, Escape or another control
/// character but a line break) and then types or presses more.
fn leaves_field_then_types(line: &Line) -> bool {
    let Line::Type { text } = line else {
        return false;
    };
    let breaks = ['\n', '\r'];
    match text
        .char_indices()
        .find(|(_, ch)| ch.is_control() && !breaks.contains(ch))
    {
        Some((i, ch)) => text[i + ch.len_utf8()..]
            .chars()
            .any(|c| breaks.contains(&c) || !c.is_control()),
        None => false,
    }
}

const KEEP_FRAMES: usize = 16;
const KEEP_TABLES: usize = 8;
/// How long after a command a focus read is sent again: the brain counts a
/// `client.state` focus only once it arrives 1.2 s after a line that may
/// have moved focus (`FOCUS_REPORT_LAG_S` in server/dispatch.py), plus room
/// for the result to reach it.
pub const FOCUS_SETTLE: Duration = Duration::from_millis(1500);

/// A burst of UI events is merged for this long before the tree is re-read,
/// so ten events in a row cause one refresh (guide §5.1).
pub const REFRESH_MERGE: Duration = Duration::from_millis(150);
/// With no event at all, the element table is refreshed at least this often,
/// so a waiter never waits forever while the controls are quiet.
pub const REFRESH_FALLBACK: Duration = Duration::from_secs(3);
/// How many recent refresh samples are kept for diagnostics.
const KEEP_REFRESH_SAMPLES: usize = 32;

/// Why a table refresh went out.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RefreshCause {
    /// A UI event was marked and its merge window passed.
    Event,
    /// No event and no refresh for [`REFRESH_FALLBACK`].
    Fallback,
}

/// One table refresh's three client-side times (guide §5.1). Seconds on the
/// session clock: when the event was marked, when the tree read began, when
/// the table left the client. Brain receipt and queryable state are the
/// brain/Aivela side's own timestamps.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RefreshSample {
    pub cause: RefreshCause,
    pub event_at: f64,
    pub capture_at: f64,
    pub sent_at: f64,
    /// Events coalesced into the burst that caused this refresh.
    pub marks: u64,
}

/// Notified after every event-driven refresh, for a host that wants the
/// trace without polling (`Client::refresh_samples` keeps the last ones).
pub type RefreshObserver = Box<dyn Fn(&RefreshSample) + Send + 'static>;

/// The burst being merged: when the collector first saw it, when the
/// platform says its first event landed, and how many events it held.
#[derive(Debug, Clone, Copy)]
struct RefreshBurst {
    started: Instant,
    event_at: f64,
    marks: u64,
}

/// The merge/fallback decision, pure so tests can pin the clock: a burst is
/// read after [`REFRESH_MERGE`], a quiet table after [`REFRESH_FALLBACK`].
fn refresh_due(burst_started: Option<Instant>, last_refresh: Option<Instant>, now: Instant) -> bool {
    match burst_started {
        Some(t) => now.duration_since(t) >= REFRESH_MERGE,
        None => last_refresh.is_some_and(|t| now.duration_since(t) >= REFRESH_FALLBACK),
    }
}

const POINTER_REFUSAL_HINT: &str =
    "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
const KEYBOARD_REFUSAL_HINT: &str = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";

struct InputRefusal {
    cmd_id: String,
    hint: &'static str,
}

/// Only attribute refusals when the plan identifies exactly one input family.
fn refusal_hint(events: &[plan::PlannedEvent]) -> Option<&'static str> {
    let (mut pointer, mut keys) = (false, false);
    for e in events {
        match e {
            plan::PlannedEvent::MouseMove { .. }
            | plan::PlannedEvent::MouseDown { .. }
            | plan::PlannedEvent::MouseUp { .. }
            | plan::PlannedEvent::Scroll { .. } => pointer = true,
            plan::PlannedEvent::KeyDown { .. }
            | plan::PlannedEvent::KeyUp { .. }
            | plan::PlannedEvent::Unicode { .. } => keys = true,
            plan::PlannedEvent::Sleep { .. } => {}
        }
    }
    match (pointer, keys) {
        (true, false) => Some(POINTER_REFUSAL_HINT),
        (false, true) => Some(KEYBOARD_REFUSAL_HINT),
        _ => None,
    }
}

/// Local, one-use evidence of a user decision. No typed text is retained.
struct UserDecision {
    cmd_id: String,
    scope: CaptureScope,
    mode: Mode,
    expires: Instant,
}

impl UserDecision {
    fn current(&self, cfg: &ClientConfig) -> bool {
        Instant::now() < self.expires && self.scope == cfg.scope && self.mode == cfg.mode
    }
}

pub struct Client<T: Transport> {
    pub cfg: ClientConfig,
    t: T,
    b: Backends,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    guard: FrameGuard,
    tables: VecDeque<(String, Vec<AxElement>)>,
    /// The last table sent, its gate-only rows (`privacy::gate_table`), and
    /// the frame size: the same again goes out as `unchanged`.
    last_table: Option<(Vec<AxElement>, Vec<AxElement>, [u32; 2])>,
    table_serial: u32,
    arbiter: InputArbiter,
    /// Platform launcher for `open "Name"` (set by the embedding client).
    opener: Option<Box<dyn Fn(&str) -> Result<(), String>>>,
    /// Successful Background actions not yet answered with a fresh frame (public #549).
    background_actions: u8,
    /// Commands not finished yet, the running one first.
    queue: VecDeque<WireCommand>,
    /// When the `wait` at the front of the queue is over.
    wake: Option<Instant>,
    /// Results not sent yet.
    finished: Vec<CommandResult>,
    stopped: bool,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// The last pixel click this client posted, with the frame it was in:
    /// a password field under it has focus for the `type` after it.
    clicked: Option<((i64, i64), Mapping)>,
    /// The last element line acted on a password field (`focus #N`,
    /// `press #N`, a confirmed `type #N`).
    secure_focus: bool,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
    /// `confirm.request`s waiting for a UI answer (`ConfirmPolicy::Ask`).
    pending_confirms: Vec<ConfirmRequest>,
    decision_contexts: std::collections::HashMap<String, UserDecision>,
    granted: Option<UserDecision>,
    /// PCM16 audio frames the brain sent for the agent's voice (`voice_out`).
    voice_out: VecDeque<Vec<u8>>,
    /// Bumped by every `live.activity interrupted`: a caller that drained
    /// chunks and sees another value afterwards drops them, for they belong
    /// to the response the user talked over.
    voice_generation: u64,
    /// The brain clock of the latest interruption. Voice stamped at or before
    /// it is still the interrupted response: the brain can be sending it
    /// when the event arrives, so it is dropped instead of queued.
    voice_drop_before: Option<f64>,
    /// Sequence number of the next `AudioIn` media frame.
    audio_seq: u32,
    bound_audio: Option<String>,
    transcribing: bool,
    external_input: Option<(String, u64, u64)>,
    takeover: bool,
    input_frozen: bool,
    local_escape: bool,
    /// Local Windows diagnostics, kept separate from the session log and wire results.
    refusals: Vec<InputRefusal>,
    /// The UI-event burst being merged, if one has been marked and not read.
    refresh_burst: Option<RefreshBurst>,
    /// When the newest element table left the client, by any path. The
    /// fallback refresh measures from here.
    last_refresh: Option<Instant>,
    /// Recent refresh samples, for diagnostics (event -> capture -> sent).
    pub refresh_samples: Vec<RefreshSample>,
    /// Session-clock time the newest element table was read (`send_table`),
    /// for hosts that correlate it with their own receipt time.
    pub last_table_at: Option<f64>,
    /// Optional observer called after each event-driven refresh.
    refresh_observer: Option<RefreshObserver>,
    /// The id of the last command this client ran (`ax_focus.after_cmd`).
    last_ran: Option<String>,
    /// When it ran, and whether the focus read since was sent once that long
    /// ago that the brain counts it (`FOCUS_SETTLE`).
    last_ran_at: Option<Instant>,
    focus_settled: bool,
    /// The `ax_focus` of the last `client.state` sent (None: none, as before
    /// the first report).
    reported_focus: Option<AxFocus>,
    /// What [`Client::keep_alive`] read and did not act on, oldest first;
    /// `pump` hands it over before reading the socket again.
    unread: VecDeque<Result<Incoming, String>>,
}

/// Messages `keep_alive` holds at most; past that it stops reading (TCP holds
/// the brain back) until `pump` catches up.
const KEEP_UNREAD: usize = 256;

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        Client {
            cfg,
            t,
            b,
            started: Instant::now(),
            ids: 0,
            session: None,
            seq: 0,
            frames: VecDeque::new(),
            opener: None,
            guard,
            tables: VecDeque::new(),
            last_table: None,
            table_serial: 0,
            arbiter: InputArbiter::new(),
            background_actions: 0,
            queue: VecDeque::new(),
            wake: None,
            finished: Vec::new(),
            stopped: false,
            monitor: None,
            clicked: None,
            secure_focus: false,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
            pending_confirms: Vec::new(),
            decision_contexts: std::collections::HashMap::new(),
            granted: None,
            voice_out: VecDeque::new(),
            voice_generation: 0,
            voice_drop_before: None,
            audio_seq: 0,
            bound_audio: None,
            transcribing: false,
            external_input: None,
            takeover: false,
            input_frozen: false,
            local_escape: false,
            refusals: Vec::new(),
            refresh_burst: None,
            last_refresh: None,
            refresh_samples: Vec::new(),
            last_table_at: None,
            refresh_observer: None,
            last_ran: None,
            last_ran_at: None,
            focus_settled: true,
            reported_focus: None,
            unread: VecDeque::new(),
        }
    }

    /// Read the brain socket for up to `timeout` without acting on anything:
    /// reading is what answers the brain's keepalive pings (the WebSocket
    /// library sends the pong on its next read). What arrives is held for
    /// `pump`, so a wait outside the session loop (the consent question) keeps
    /// the session open and acts on nothing before the user said yes. Stops
    /// reading once the brain closed or the socket failed.
    pub fn keep_alive(&mut self, timeout: Duration) {
        if self.unread.len() >= KEEP_UNREAD || matches!(self.unread.back(), Some(Ok(Incoming::Closed)) | Some(Err(_))) {
            return;
        }
        match self.t.recv(timeout) {
            Ok(None) => {}
            Ok(Some(m)) => self.unread.push_back(Ok(m)),
            Err(e) => self.unread.push_back(Err(e)),
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    fn record_action(&mut self) {
        if self.cfg.mode == Mode::Background {
            self.background_actions = self.background_actions.saturating_add(1);
        }
    }

    /// Successful Background actions since the last call, including those
    /// before a refusal (public #549: each gets a fresh frame).
    pub(crate) fn take_background_actions(&mut self) -> u8 {
        std::mem::take(&mut self.background_actions)
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        let mut modes = vec![Mode::DryRun];
        if self.cfg.mode != Mode::DryRun {
            modes.push(self.cfg.mode);
        }
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if target_app.is_some() {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables need a bound target
        }
        for extra in &self.cfg.extra_capabilities {
            if !capabilities.contains(extra) {
                capabilities.push(extra.clone());
            }
        }
        // The brain uses the first display until the frame metadata arrives.
        let mut displays = self.b.capture.displays();
        if self.cfg.platform.as_deref() == Some("windows")
            && let CaptureScope::Private { display, .. } = self.cfg.scope
            && let Some(index) = displays.iter().position(|d| d.id == display)
        {
            displays[..=index].rotate_right(1);
        }
        let mut create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays,
            modes,
            mode: self.cfg.mode,
            input_backend: if self.cfg.mode.posts_nothing() {
                "dry-run".into()
            } else {
                self.b.input.name().into()
            },
            target_app,
            capabilities,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            platform: self.cfg.platform.clone(),
            owner_nonce: None,
            owner_proof: None,
        };
        let mut expected = None;
        if let Some(token) = &self.cfg.owner_token {
            let nonce = owner::random_hex()?;
            create.owner_proof = Some(owner::proof(token, owner::Role::App, &nonce));
            expected = Some(owner::proof(token, owner::Role::Brain, &nonce));
            create.owner_nonce = Some(nonce);
        }
        self.send(ev::SESSION_CREATE, &create)?;
        let deadline = Instant::now() + timeout;
        let Some(expected) = expected else {
            while Instant::now() < deadline {
                let event = self.pump(deadline - Instant::now()).map_err(another_freefall)?;
                if let Some(BrainEvent::SessionCreated(c)) = event {
                    return Ok(c);
                }
            }
            return Err("no session.created from the brain".into());
        };
        // Until the brain proves the token, nothing it sends is acted on:
        // only session.created is read and every other event is dropped (no
        // command runs, no element table or confirmation reply goes out), as
        // in the Mac app. A brain started with a token closes a session that
        // does not prove it; one that does not answer is no more ours.
        while Instant::now() < deadline {
            let text = match self.t.recv(deadline - Instant::now()) {
                Ok(None) | Ok(Some(Incoming::Binary(_))) => continue,
                Ok(Some(Incoming::Text(t))) => t,
                Ok(Some(Incoming::Closed)) => {
                    let why = closed(self.t.close_reason());
                    return Err(another_freefall(format!("{NOT_OURS} ({why})")));
                }
                Err(e) => return Err(format!("{NOT_OURS} ({e})")),
            };
            let Ok(BrainEvent::SessionCreated(c)) = BrainEvent::parse(&text) else {
                continue;
            };
            if !c.owner_proof.as_deref().is_some_and(|p| owner::matches(p, &expected)) {
                return Err(NOT_OURS.into());
            }
            self.handle(&BrainEvent::SessionCreated(c.clone()))?;
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send(ev::INPUT_TEXT_APPEND, &json!({ "text": text }))
    }

    /// Arm takeover only for a task on a negotiated write-hold endpoint.
    pub fn watch_external_input(&mut self, task: Option<(String, u64, u64)>) {
        self.external_input = task;
    }

    pub fn input_taken_over(&self) -> bool {
        self.takeover
    }

    pub fn take_recording_escape(&mut self) -> bool {
        std::mem::take(&mut self.local_escape)
    }

    /// Called only after a trusted controller publishes a released fence.
    pub fn release_fence(&mut self) {
        if self.bound_audio.is_none() {
            self.takeover = false;
            self.input_frozen = false;
        }
    }

    pub fn freeze_input(&mut self) {
        self.input_frozen = true;
        self.revoke_decisions();
        self.release_input();
        self.wake = None;
    }

    /// Register the stream before PCM. The media sequence is independent of video.
    pub fn start_bound_audio(&mut self, mut data: Value) -> Result<(), String> {
        let id = data["utterance_id"].as_str().unwrap_or_default().to_owned();
        let app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => name.as_str(),
            CaptureScope::FullScreen { .. } => "",
        };
        if self.stopped
            || self.bound_audio.is_some()
            || !data.is_object()
            || id.is_empty()
            || id.len() > 96
            || data["mode"] != self.cfg.mode.as_str()
            || data["scope"] != app
        {
            return Err("invalid_voice_binding".into());
        }
        data["audio_seq_begin"] = json!(self.audio_seq.wrapping_add(1));
        let _: crate::protocol::brain::TurnBegin =
            serde_json::from_value(data.clone()).map_err(|_| "invalid_voice_binding")?;
        self.freeze_input();
        self.send(ev::INPUT_TURN_BEGIN, &data)?;
        self.bound_audio = Some(id);
        self.transcribing = false;
        self.local_escape = false;
        Ok(())
    }

    pub fn finish_bound_audio(&mut self, id: &str, cancel: bool) -> Result<(), String> {
        if self.bound_audio.as_deref() != Some(id) {
            return Err("stale_voice_binding".into());
        }
        if self.transcribing && !cancel {
            return Err("turn_already_ended".into());
        }
        self.transcribing = !cancel;
        if cancel {
            self.bound_audio = None;
        }
        self.send(
            if cancel {
                ev::INPUT_TURN_CANCEL
            } else {
                ev::INPUT_TURN_END
            },
            &json!({"utterance_id":id}),
        )
    }

    pub fn complete_bound_audio(&mut self, id: &str) {
        if self.bound_audio.as_deref() == Some(id) {
            self.bound_audio = None;
            self.transcribing = false;
        }
    }

    /// Drop the pending PTT buffer without finalizing or submitting it.
    pub fn cancel_audio(&mut self) -> Result<(), String> {
        self.send(ev::INPUT_AUDIO_CANCEL, &json!({}))
    }

    /// Explicit task submission is capability-gated by the desktop host.
    /// Never downgrade to input.text.append: that route can interpret text as
    /// a change to an already running task.
    pub fn send_explicit_task(
        &mut self,
        text: &str,
        command_id: &str,
        scope: &str,
        mode: &str,
        replay: bool,
    ) -> Result<(), String> {
        let bound_scope = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => name.as_str(),
            CaptureScope::FullScreen { .. } => "",
        };
        if self.stopped
            || scope != bound_scope
            || command_id.is_empty()
            || command_id.len() > 96
            || !command_id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
            || text.trim().is_empty()
            || text.chars().count() > 4000
            || scope.chars().count() > 512
            || mode != self.cfg.mode.as_str()
        {
            return Err("invalid explicit task".into());
        }
        self.send(
            ev::INPUT_TASK_ENQUEUE,
            &json!({"text": text, "command_id": command_id, "scope": scope, "mode": mode, "replay": replay}),
        )
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        if self.stopped || self.guard.tripped().is_some() {
            return Ok(false);
        }
        // Live layout first (#748): bounds, windows and input must agree
        // with the OS right now, not with startup coordinates.
        self.b.capture.refresh();
        let display = self.cfg.scope.display();
        let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
        let windows = self.b.capture.windows();
        let mut plan = match privacy::plan_capture(&self.cfg.scope, bounds, &windows) {
            Ok(p) => p,
            Err(why) => {
                self.log.push(format!("no frame: {why:?}"));
                return Ok(false);
            }
        };
        if self.cfg.hide_password_managers {
            // Read before the grab; the backend reads again after it (CapturePlan::hidden_after_grab).
            plan.hide = privacy::hidden_rects(
                &self.b.capture.password_manager_windows_for(plan.target_pid),
                plan.region,
            );
            plan.hide_password_managers = true;
        }
        // Commands run in this same loop, so every input acknowledged so far
        // was posted before this instant and none during the grab.
        let captured = self.now();
        let frame = self.b.capture.grab(display, &plan)?;
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.log
                .push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        self.seq += 1;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        let private = plan.keep.is_some();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / plan.region[2],
            changed_rect: None,
            region: private.then_some(plan.region),
            windows: plan.windows,
            captured: Some(captured),
        };
        self.send(ev::FRAME_META, &meta)?;
        self.frames.push_back((
            seq,
            Mapping {
                region: plan.region,
                frame: size,
            },
        ));
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        if let Some(target) = self.binding()
            && let Err(e) = self.send_table(target, seq, plan.region, size, self.now())
        {
            // The frame is already on the wire. A slow or hanging UIA
            // provider must not fail the capture (or block the user's task):
            // the table is skipped and the error is logged for diagnostics.
            self.log.push(format!("element table skipped: {e}"));
        }
        Ok(true)
    }

    /// Consume the platform's UI-event mark. Once a burst has been merging for
    /// [`REFRESH_MERGE`], or once nothing has refreshed the table for
    /// [`REFRESH_FALLBACK`], re-read the target's tree and send its table at
    /// once instead of waiting for the periodic capture. Returns whether a
    /// table went out.
    ///
    /// The caller drives this every loop while it wants fresh controls (the
    /// app: while a task runs or Live is on); the periodic capture stays as
    /// the fallback. Both paths share [`Client::send_table`]'s de-duplication,
    /// so one change is sent once: a quiet tree comes back as
    /// `unchanged: true`, which still advances `frame_seq` and wakes the
    /// brain's waiters (`ElementStore::wait_for`).
    pub fn refresh_tick(&mut self) -> Result<bool, String> {
        if self.stopped || self.guard.tripped().is_some() {
            return Ok(false);
        }
        // Take at most one coalesced mark per tick. A callback only marks on
        // its own thread; this read is the single consumer.
        if let Some(mark) = self.b.ax.take_refresh_mark() {
            let age = Duration::from_millis(clock::process_ms().saturating_sub(mark.at_ms));
            let event_at = self.now() - age.as_secs_f64().min(self.now());
            self.refresh_burst = Some(match self.refresh_burst {
                Some(b) => RefreshBurst {
                    marks: b.marks + mark.marks,
                    ..b
                },
                None => RefreshBurst {
                    started: Instant::now(),
                    event_at,
                    marks: mark.marks,
                },
            });
        }
        if !refresh_due(self.refresh_burst.map(|b| b.started), self.last_refresh, Instant::now()) {
            return Ok(false);
        }
        let burst = self.refresh_burst.take();
        let cause = if burst.is_some() {
            RefreshCause::Event
        } else {
            RefreshCause::Fallback
        };
        let Some(target) = self.binding() else {
            return Ok(false);
        };
        let capture_at = self.now();
        // Table-only refresh on the newest frame's mapping; with no frame yet
        // a full capture brings one.
        let result = match self.frames.back().map(|(_, m)| (m.region, m.frame)) {
            Some((region, size)) => self.send_table(target, self.seq, region, size, capture_at),
            None => self.capture_once().map(|_| ()),
        };
        result?;
        let sample = RefreshSample {
            cause,
            event_at: burst.map_or(capture_at, |b| b.event_at),
            capture_at,
            sent_at: self.now(),
            marks: burst.map_or(0, |b| b.marks),
        };
        self.push_sample(sample);
        Ok(true)
    }

    /// Notified after every event-driven refresh (see [`Client::refresh_samples`]).
    pub fn set_refresh_observer(&mut self, observer: RefreshObserver) {
        self.refresh_observer = Some(observer);
    }

    fn push_sample(&mut self, sample: RefreshSample) {
        self.refresh_samples.push(sample);
        if self.refresh_samples.len() > KEEP_REFRESH_SAMPLES {
            self.refresh_samples.remove(0);
        }
        if let Some(observer) = &self.refresh_observer {
            observer(&sample);
        }
    }

    fn send_table(
        &mut self,
        target: TargetBinding,
        seq: u32,
        region: [f64; 4],
        size: [u32; 2],
        observed_at: f64,
    ) -> Result<(), String> {
        let tree = self.b.ax.tree(target, region, size)?;
        self.report_focus(&tree, target)?;
        let (elements, truncated) = privacy::element_table(&tree, target, size);
        let offscreen = privacy::gate_table(&tree, target, size, &elements);
        if self.last_table.as_ref() == Some(&(elements.clone(), offscreen.clone(), size))
            && let Some((table, _)) = self.tables.back()
        {
            let table = table.clone();
            let sent = self.send(
                ev::AX_ELEMENTS,
                &AxElements {
                    table,
                    frame_seq: seq,
                    frame: size,
                    elements: None,
                    truncated: None,
                    unchanged: Some(true),
                    offscreen: None,
                },
            );
            if sent.is_ok() {
                self.last_table_at = Some(observed_at);
                self.last_refresh = Some(Instant::now());
            }
            return sent;
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        self.tables.push_back((table.clone(), elements.clone()));
        while self.tables.len() > KEEP_TABLES {
            self.tables.pop_front();
        }
        self.last_table = Some((elements.clone(), offscreen.clone(), size));
        let sent = self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
                offscreen: (!offscreen.is_empty()).then_some(offscreen),
            },
        );
        if sent.is_ok() {
            self.last_table_at = Some(observed_at);
            self.last_refresh = Some(Instant::now());
        }
        sent
    }

    /// Receive and handle at most one message, and carry on after a `wait`
    /// that is over. Returns early when a `wait` ends before `timeout`.
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        let left = |t: Instant| t.saturating_duration_since(Instant::now());
        let timeout = self.wake.map_or(timeout, |t| timeout.min(left(t)));
        let incoming = match self.unread.pop_front() {
            Some(unread) => Some(unread?),
            None => self.t.recv(timeout)?,
        };
        let text = match incoming {
            // Only when nothing has arrived: a stop already sent comes first.
            None => return self.run_queue().map(|_| None),
            Some(Incoming::Binary(bytes)) => {
                // Agent voice (voice_out): hand the PCM16 24 kHz mono chunk to
                // the app for playback. A chunk of a response the user
                // interrupted can still arrive here after the event: drop it,
                // never queue it for playback.
                if let Ok((MediaKind::VoiceOut, ts, _seq, payload)) = media::decode(&bytes)
                    && !payload.is_empty()
                    && !self.voice_is_stale(ts)
                {
                    self.voice_out.push_back(payload.to_vec());
                }
                return Ok(None);
            }
            Some(Incoming::Closed) => return Err(closed(self.t.close_reason())),
            Some(Incoming::Text(t)) => t,
        };
        let (mut event, ts) = BrainEvent::parse_with_ts(&text)?;
        if let BrainEvent::ConfirmRequest(request) = &mut event {
            // Keep the value out of the pending UI, including on an expired
            // confirmation. Clamp timers before the native host uses them.
            request.countdown_s = request.countdown_s.clamp(0.0, 60.0);
            request.summary = without_typed_text(&request.summary);
        }
        self.handle_at(&event, ts)?;
        Ok(Some(event))
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        self.handle_at(event, 0.0)
    }

    /// `handle`, with the brain clock of the envelope the event came in.
    fn handle_at(&mut self, event: &BrainEvent, ts: f64) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => {
                self.revoke_decisions();
                self.session = Some(c.session.clone());
            }
            BrainEvent::Label(l) => {
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS, what is left never runs and
                    // nothing stays held; the brain forgets its holds here too.
                    self.revoke_decisions();
                    self.queue.clear();
                    self.wake = None;
                    self.release_input();
                }
                self.labels.push(l.label.clone());
            }
            BrainEvent::Say(s) => self.said.push(s.text.clone()),
            BrainEvent::Error(e) => self
                .log
                .push(without_typed_text(&format!("brain error {}: {}", e.code, e.message))),
            BrainEvent::Commands(c) => {
                self.queue.extend(c.cmds.iter().cloned());
                self.run_queue()?;
            }
            BrainEvent::ConfirmRequest(r) => match self.cfg.confirm {
                ConfirmPolicy::Ask if !self.stopped => {
                    // Surfaced to the UI; answered later with `answer_confirm`.
                    // Never approved here: only the user's explicit answer is.
                    self.log
                        .push(without_typed_text(&format!("confirm asked: {}", r.summary)));
                    self.granted = None;
                    if self.pending_confirms.iter().any(|p| p.confirm_id == r.confirm_id) {
                        return Err("duplicate confirmation request".into());
                    }
                    self.decision_contexts.insert(
                        r.confirm_id.clone(),
                        UserDecision {
                            cmd_id: r.cmd_id.clone().unwrap_or_default(),
                            scope: self.cfg.scope.clone(),
                            mode: self.cfg.mode,
                            expires: Instant::now() + Duration::from_secs_f64(r.countdown_s),
                        },
                    );
                    self.pending_confirms.push(r.clone());
                }
                policy => {
                    let approved = policy == ConfirmPolicy::Approve && !self.stopped;
                    self.log
                        .push(without_typed_text(&format!("confirm {:?}: {}", approved, r.summary)));
                    self.send(
                        ev::CONFIRM_REPLY,
                        &ConfirmReply {
                            confirm_id: r.confirm_id.clone(),
                            approved,
                        },
                    )?;
                }
            },
            BrainEvent::AxQuery(q) => {
                // Only the bound target's elements; without one, nothing (no other app is read).
                let (elements, frame) = match (self.binding(), self.frames.back().map(|(_, m)| *m)) {
                    (Some(target), Some(m)) => {
                        let tree = self.b.ax.tree(target, m.region, m.frame)?;
                        (privacy::element_table(&tree, target, m.frame).0, Some(m.frame))
                    }
                    _ => (Vec::new(), None),
                };
                let app = match &self.cfg.scope {
                    CaptureScope::Private { name, .. } => Some(name.clone()),
                    CaptureScope::FullScreen { .. } => None,
                };
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        query_id: q.query_id.clone(),
                        app,
                        elements,
                        frame,
                    },
                )?;
            }
            BrainEvent::TaskUpdated(_)
            | BrainEvent::LiveState(_)
            | BrainEvent::TurnHold(_)
            | BrainEvent::TurnTranscript(_)
            | BrainEvent::LiveTranscript(_)
            | BrainEvent::InkDraw(_)
            | BrainEvent::RuntimeReady(_)
            | BrainEvent::RuntimeStopped(_)
            | BrainEvent::Other(_) => {}
            // The user talked over the agent: what is buffered was never
            // played and what is still in flight is the interrupted reply.
            // Both go; the microphone keeps running.
            BrainEvent::LiveActivity(a) => {
                if a.interrupted == Some(true) {
                    self.voice_out.clear();
                    self.voice_generation = self.voice_generation.wrapping_add(1);
                    self.voice_drop_before = Some(ts);
                }
            }
        }
        Ok(())
    }

    /// Is this voice chunk from a response the user interrupted?
    fn voice_is_stale(&self, ts: f64) -> bool {
        self.voice_drop_before.is_some_and(|before| ts <= before)
    }

    /// Changes on every `live.activity interrupted`. A caller that drained
    /// voice chunks and sees another value afterwards drops them.
    pub fn voice_generation(&self) -> u64 {
        self.voice_generation
    }

    /// Run queued commands up to a `wait` that is not over, and send their
    /// results. It never sleeps: frames, queries and stop go on meanwhile.
    fn run_queue(&mut self) -> Result<(), String> {
        while let Some(c) = self.queue.front().cloned() {
            // The user moves first: a takeover or Esc twice since the last
            // command NACKs the rest, which then never run.
            if self.poll_user()? != Decision::Ignore {
                break;
            }
            if let Ok(Line::Wait { ms }) = lines::parse(&c.line)
                && !self.stopped
            {
                let now = Instant::now();
                if now < *self.wake.get_or_insert(now + Duration::from_millis(ms)) {
                    break;
                }
                self.wake = None;
            }
            let result = self.execute(&c);
            self.finished.push(result);
            self.queue.pop_front();
        }
        self.send_results()
    }

    fn send_results(&mut self) -> Result<(), String> {
        if self.finished.is_empty() {
            return Ok(());
        }
        let results = std::mem::take(&mut self.finished);
        self.results.extend(results.iter().cloned());
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        // Consume on every attempt, including a mismatch or a failed action.
        // A remote "confirmed" flag alone is never a local user's decision.
        let user_approved = self
            .granted
            .take()
            .is_some_and(|v| c.confirmed == Some(true) && v.cmd_id == c.cmd_id && v.current(&self.cfg));
        let outcome = self.run(c, user_approved);
        self.last_ran = Some(c.cmd_id.clone());
        self.last_ran_at = Some(Instant::now());
        self.focus_settled = false;
        let at = self.now();
        match outcome {
            Ok(observed) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: true,
                at,
                error: None,
                observed: Some(observed),
            },
            Err(error) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: false,
                at,
                error: Some(error),
                observed: None,
            },
        }
    }

    fn run(&mut self, c: &WireCommand, user_approved: bool) -> Result<Value, String> {
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        let line = lines::parse(&c.line).map_err(|e| format!("bad_command: {e}"))?;
        if self.input_frozen && line.posts_input() && !matches!(line, Line::Release { .. }) {
            return Err("input_frozen".into());
        }
        if !line.posts_input() {
            return Ok(json!({ "via": "noop" }));
        }
        let target = self.binding();
        safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, target.is_some())?;
        if line.is_element() {
            return self.run_element(c, &line, user_approved);
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["release all"] }));
            }
            // The brain's own `release all` ends a drag where the pointer is.
            let released = self.release(false);
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if let Line::Open { target } = &line {
            return self.open(target);
        }
        let mapping = if plan::needs_mapping(&line) {
            let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
            let mapping = self
                .frames
                .iter()
                .find(|(s, _)| *s == seq)
                .map(|(_, m)| *m)
                .ok_or("no_frame_mapping")?;
            Some(mapping)
        } else {
            None
        };
        let events = match mapping {
            Some(mapping) => plan::plan(&line, &mapping)?,
            None => plan::plan_unmapped(&line)?,
        };
        if self.cfg.mode == Mode::DryRun {
            let planned: Vec<String> = events.iter().map(ToString::to_string).collect();
            return Ok(json!({ "via": "dry-run", "planned": planned }));
        }
        // Fail closed: typing into a password field needs the user's yes on
        // this very line, whatever the brain could name. Nothing is typed;
        // the brain asks and sends the line again with `confirmed`.
        // Return submits the field and Space presses what has focus, so they
        // need the yes too; text that leaves the field with Tab and goes on
        // lands in a field this read never saw, so it needs one whatever the
        // focus (found in review).
        // On a frame this client no longer holds (or none named), those
        // lines stay refused even with the yes, as before keys and text ran
        // without their frame: credentials are only typed against the frame
        // the user saw. Keys and text into any other field still run.
        let frame_retained = c
            .frame_seq
            .or(c.seq)
            .is_some_and(|seq| self.frames.iter().any(|(s, _)| *s == seq));
        if mapping.is_none()
            && !frame_retained
            && (leaves_field_then_types(&line) || (into_focused_field(&line) && self.types_into_secure()))
        {
            return Err("no_frame_mapping".into());
        }
        if !user_approved && (leaves_field_then_types(&line) || (into_focused_field(&line) && self.types_into_secure()))
        {
            return Err(privacy::SECURE_FIELD.into());
        }
        let via = self.post(&c.cmd_id, &events, target)?;
        if !matches!(
            line,
            Line::Move { .. } | Line::Release { .. } | Line::Scroll { dx: 0, dy: 0, .. }
        ) {
            self.record_action();
        }
        match line {
            Line::Click { x, y, .. } | Line::Double { x, y } => {
                self.clicked = Some(((x, y), mapping.expect("click requires a frame mapping")));
                self.secure_focus = false;
            }
            _ => {}
        }
        Ok(json!({ "via": via }))
    }

    fn post(
        &mut self,
        cmd_id: &str,
        events: &[plan::PlannedEvent],
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        self.b.input.post(events, self.cfg.mode, target).inspect_err(|e| {
            // Part of the events may have gone out: let go of anything
            // the agent still holds before reporting the failure.
            let released = self.release_input();
            if !released.is_empty() {
                self.log.push(format!("released after a failed post: {released:?}"));
            }
            if self.cfg.platform.as_deref() == Some("windows")
                && self.cfg.mode == Mode::Background
                && e == "off_target_window"
                && let Some(hint) = refusal_hint(events)
            {
                self.refusals.push(InputRefusal {
                    cmd_id: cmd_id.to_string(),
                    hint,
                });
            }
        })
    }

    /// Whether keys would land in a password field of the bound target: the
    /// last element line focused one, it has keyboard focus, or the last
    /// click landed in one. Reads roles, frames and focus only (no value).
    /// Fails closed: a read that fails (a timeout, a dead bus) or no frame
    /// to read it for counts as a password field. Without a target nothing
    /// is read (no other app's tree). Full-screen Drive needs a fresh
    /// explicit user decision before issuing potentially sensitive input.
    fn types_into_secure(&mut self) -> bool {
        if self.secure_focus {
            return true;
        }
        let Some(target) = self.binding() else {
            return true;
        };
        let (clicked, m) = match self.clicked {
            Some((p, m)) => (Some(p), m),
            None => match self.frames.back() {
                Some((_, m)) => (None, *m),
                None => return true,
            },
        };
        match self.b.ax.tree(target, m.region, m.frame) {
            Ok(tree) => privacy::types_into_secure(&tree, target, clicked),
            Err(e) => {
                self.log
                    .push(format!("focus read failed, counted as a password field: {e}"));
                true
            }
        }
    }

    /// Let go of every key and button the agent holds (drive mode), as a stop
    /// does: a held mouse button goes back to where it went down first.
    /// Returns the names released; a failure is logged, never fatal.
    pub fn release_input(&mut self) -> Vec<String> {
        self.release(true)
    }

    fn release(&mut self, back: bool) -> Vec<String> {
        if self.cfg.mode.posts_nothing() {
            return Vec::new();
        }
        let res = if back {
            self.b.input.let_go()
        } else {
            self.b.input.release_all()
        };
        match res {
            Ok(names) => names,
            Err(e) => {
                self.log.push(format!("release failed: {e}"));
                Vec::new()
            }
        }
    }

    /// The OS user-input monitor, polled between brain messages and before
    /// every command.
    pub fn set_user_monitor(&mut self, monitor: UserMonitor) {
        self.monitor = Some(monitor);
    }

    /// Install the platform launcher used by `open "Name"`. The app passes a
    /// Windows ShellExecute launcher; without one `open` stays unsupported.
    pub fn set_opener(&mut self, opener: Box<dyn Fn(&str) -> Result<(), String>>) {
        self.opener = Some(opener);
    }

    /// Feed everything the user did since the last poll to the session.
    /// Returns the strongest decision (KillAll over Interrupt over Ignore).
    pub fn poll_user(&mut self) -> Result<Decision, String> {
        let events = match self.monitor.as_mut() {
            Some(m) => m(),
            None => return Ok(Decision::Ignore),
        };
        let mut strongest = Decision::Ignore;
        for e in events {
            match self.on_user_event(e)? {
                Decision::KillAll => strongest = Decision::KillAll,
                Decision::Interrupt if strongest == Decision::Ignore => strongest = Decision::Interrupt,
                _ => {}
            }
        }
        Ok(strongest)
    }

    /// `open "name"`: no input events. A session with a target app opens only
    /// that app (`Notepad` is `notepad.exe`). Dry-run plans it; the clients
    /// have no launcher yet, so acting says so instead of acknowledging it.
    fn open(&self, name: &str) -> Result<Value, String> {
        let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope
            && app(name) != app(target)
        {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["open"] }));
        }
        if let Some(opener) = &self.opener {
            opener(name)?;
            return Ok(json!({ "via": "shell-open" }));
        }
        Err("bad_command: this client cannot open apps or folders yet".into())
    }

    fn run_element(&mut self, c: &WireCommand, line: &Line, user_approved: bool) -> Result<Value, String> {
        let target = self.binding().ok_or("no_target_app")?;
        let r = c.element.as_ref().ok_or("bad_command: element line without a table")?;
        let n = match line {
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => *n,
            _ => unreachable!(),
        };
        if n != r.n {
            return Err("bad_command: element id differs from the table reference".into());
        }
        let (_, table) = self.tables.iter().find(|(t, _)| *t == r.table).ok_or("stale_target")?;
        let el = table.iter().find(|e| e.n == Some(n)).cloned().ok_or("stale_target")?;
        // Re-read: the element must still be there with the same role, name and frame.
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, _) = privacy::element_table(&tree, target, m.frame);
        let same = |e: &AxElement| {
            e.role == el.role
                && (
                    e.title.as_ref(),
                    e.label.as_ref(),
                    e.placeholder.as_ref(),
                    e.id.as_ref(),
                ) == (
                    el.title.as_ref(),
                    el.label.as_ref(),
                    el.placeholder.as_ref(),
                    el.id.as_ref(),
                )
                && (e.x - el.x).abs() <= 1
                && (e.y - el.y).abs() <= 1
                && (e.w - el.w).abs() <= 1
                && (e.h - el.h).abs() <= 1
        };
        let current = now.into_iter().find(same).ok_or("stale_target")?;
        let action = match line {
            Line::PressElement { .. } => AxAction::Press,
            Line::FocusElement { .. } => AxAction::Focus,
            Line::TypeElement { text, .. } => AxAction::Insert(text.clone()),
            _ => unreachable!(),
        };
        if current.enabled == Some(false) && action != AxAction::Focus {
            return Err("element_disabled".into());
        }
        // Background mode must not steal foreground focus (#747): a Focus
        // action (or Press on a text field, which focuses) is refused
        // recoverably so the planner can use coordinates or ask for Drive.
        // Dry-run above already planned it without posting anything.
        // A password row: every element line on it would focus it (`type #N`
        // focuses it before the keys), so in Background it is refused here,
        // before the `secure_field` check, whether or not the line carries the
        // yes: the user is never asked for a line that cannot run.
        let secure_row = current.role == privacy::SECURE_ROLE;
        if self.cfg.mode == Mode::Background && secure_row {
            return Err(privacy::SECURE_BACKGROUND_FOCUS.into());
        }
        if self.cfg.mode == Mode::Background
            && (matches!(action, AxAction::Focus)
                || (matches!(action, AxAction::Press)
                    && matches!(current.role.as_str(), "field" | "combobox" | "document")))
        {
            return Err(
                "background_focus: focusing would steal the foreground in Background mode; use coordinates or Drive mode"
                    .into(),
            );
        }
        let read_back = json!({ "role": current.role, "title": current.title, "label": current.label });
        if self.cfg.mode == Mode::DryRun {
            let verb = match action {
                AxAction::Press => "press",
                AxAction::Focus => "focus",
                AxAction::Insert(_) => "insert",
            };
            return Ok(json!({ "via": "dry-run", "planned": [format!("ax {verb} #{n}")], "element": read_back }));
        }
        // Focus moves to this element (or stays where it was if acting fails).
        self.clicked = None;
        let secure = current.role == privacy::SECURE_ROLE;
        if secure && let AxAction::Insert(text) = &action {
            // Never typed into without the user's yes on this line. With it:
            // AX focus, then the keys (a password field's value is never read
            // or set through accessibility).
            if !user_approved {
                return Err(privacy::SECURE_FIELD.into());
            }
            self.b.ax.act(target, &current, &AxAction::Focus)?;
            self.secure_focus = true;
            let events = plan::plan(&Line::Type { text: text.clone() }, &m)?;
            let via = self.post(&c.cmd_id, &events, Some(target))?;
            self.record_action();
            return Ok(json!({ "via": via, "element": read_back }));
        }
        let via = self.b.ax.act(target, &current, &action)?;
        self.secure_focus = secure;
        self.record_action();
        Ok(json!({ "via": via, "element": read_back }))
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight.
    ///
    /// Takeover follows the macOS client: it applies while commands are in
    /// flight or the agent holds a key or button, and not in background or
    /// guide mode (the user keeps working elsewhere there). Esc twice applies
    /// in every mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        let interrupts = !matches!(self.cfg.mode, Mode::Background | Mode::Guide);
        let escape = matches!(e.kind, crate::safety::UserEventKind::KeyDown { escape: true });
        let local_escape = escape && self.bound_audio.is_some() && e.tag != crate::safety::EVENT_TAG;
        self.local_escape |= local_escape;
        let busy = !local_escape
            && (self.external_input.is_some()
                || interrupts && (!self.queue.is_empty() || !self.b.input.held().is_empty()));
        let d = self.arbiter.observe(e, busy);
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => NackScope::UserInput,
            Decision::KillAll => {
                self.stopped = true;
                NackScope::Escape
            }
        };
        self.revoke_decisions();
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope,
            cmd_ids,
            released,
        };
        if d == Decision::Interrupt
            && let Some((id, revision, generation)) = self.external_input.as_ref()
        {
            // A structured task can own a tool write without a local HID queue.
            // A normal NACK would stop the whole task instead of pausing it.
            self.input_frozen = true;
            if !self.takeover {
                self.takeover = true;
                self.send(
                    ev::INPUT_TAKEOVER,
                    &json!({"task_id":id,"revision":revision,
                    "session_generation":generation,"reason":"user_input"}),
                )?;
            }
        } else {
            self.send(ev::INPUT_NACK, &nack)?;
        }
        self.send_results()?;
        Ok(d)
    }

    /// `client.state` with the pointer and held keys. `frontmost` is the
    /// frontmost app instance; only the target's name is ever sent.
    /// The pid of the bound target app, when this session is scoped to one.
    pub fn target_pid(&self) -> Option<u32> {
        self.binding().map(|b| b.pid)
    }

    /// Send a lightweight WinEvent dirty hint for the bound target app. The
    /// payload is only its pid; no element text or value leaves this process.
    pub fn send_window_dirty(&mut self, pid: u32) -> Result<(), String> {
        self.send(ev::WINDOW_DIRTY, &json!({ "pid": pid }))
    }

    pub fn send_state(
        &mut self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        let state = ClientState {
            held,
            frontmost_app: privacy::frontmost_for_wire(frontmost, &self.cfg.scope),
            pointer,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            ax_focus: self.reported_focus.clone(),
        };
        self.send(ev::CLIENT_STATE, &state)
    }

    /// The capture mapping of the newest frame: its region in screen points
    /// and the frame's pixel size. Overlay coordinates (frame pixels) become
    /// screen points through it: `x = region[0] + fx * region[2] / frame[0]`.
    pub fn latest_mapping(&self) -> Option<([f64; 4], [u32; 2])> {
        self.frames.back().map(|(_, m)| (m.region, m.frame))
    }

    /// `confirm.request`s waiting for a UI answer (`ConfirmPolicy::Ask`).
    pub fn pending_confirms(&self) -> &[ConfirmRequest] {
        &self.pending_confirms
    }

    fn revoke_decisions(&mut self) {
        self.granted = None;
        self.decision_contexts.clear();
        self.pending_confirms.clear();
    }

    /// The user's explicit answer to a surfaced confirmation. Refused when
    /// no such confirmation is waiting. Never approves a stopped session.
    pub fn answer_confirm(&mut self, confirm_id: &str, approved: bool) -> Result<(), String> {
        let Some(pos) = self.pending_confirms.iter().position(|c| c.confirm_id == confirm_id) else {
            return Err("no such pending confirmation".into());
        };
        self.pending_confirms.remove(pos);
        let context = self.decision_contexts.remove(confirm_id);
        let approved = approved && !self.stopped && context.as_ref().is_some_and(|v| v.current(&self.cfg));
        self.granted = None;
        self.log.push(format!("confirm {:?}: {confirm_id}", approved));
        self.send(
            ev::CONFIRM_REPLY,
            &ConfirmReply {
                confirm_id: confirm_id.to_string(),
                approved,
            },
        )?;
        if approved {
            self.granted = context.filter(|v| !v.cmd_id.is_empty());
        }
        Ok(())
    }

    /// Stream one PCM16 24 kHz mono microphone chunk (`AudioIn` media frame).
    pub fn send_audio(&mut self, pcm: &[u8]) -> Result<(), String> {
        if self.transcribing || self.stopped {
            return Err("recording_closed".into());
        }
        if pcm.is_empty() || pcm.len() % 2 != 0 {
            return Err("audio is PCM16: an even, non-zero length".into());
        }
        self.audio_seq = self.audio_seq.wrapping_add(1);
        let frame = media::encode(MediaKind::AudioIn, self.now(), self.audio_seq, pcm);
        self.t.send_binary(frame)
    }

    /// End of a push to talk (or an empty recording). `pointer` is where the
    /// user pointed when the talk keys were released (instant "click").
    pub fn send_audio_end(&mut self, pointer: Option<(f64, f64)>) -> Result<(), String> {
        let data = match pointer {
            Some((x, y)) => json!({ "pointer": { "x": x, "y": y } }),
            None => json!({}),
        };
        self.send(ev::INPUT_AUDIO_END, &data)
    }

    /// Start the always-on live voice session; audio then streams continuously.
    pub fn send_live_start(&mut self, provider: Option<&str>, speak: bool) -> Result<(), String> {
        let mut data = json!({ "speak": speak });
        if let Some(p) = provider {
            data["provider"] = json!(p);
        }
        self.send(ev::LIVE_START, &data)
    }

    pub fn send_live_stop(&mut self) -> Result<(), String> {
        self.send(ev::LIVE_STOP, &json!({}))
    }

    /// Chunks of the agent's voice (`voice_out`) received since the last call.
    pub fn take_voice_out(&mut self) -> Vec<Vec<u8>> {
        self.voice_out.drain(..).collect()
    }

    /// The user's Stop button (the same stop as Esc twice): cancels queued
    /// commands, lets go of held input and tells the brain. The session is
    /// stopped for good afterwards; open a new one for the next request.
    pub fn user_stop(&mut self) -> Result<(), String> {
        if self.stopped {
            return Ok(());
        }
        self.stopped = true;
        self.revoke_decisions();
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: stopped by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope: NackScope::Escape,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()
    }

    /// Tell the brain what has keyboard focus in the bound target, read from
    /// the tree of the frame just captured: `client.state` `ax_focus` with the
    /// element's role and name, never its value, and `after_cmd`, the last
    /// command run before the read (the brain ignores a report older than a
    /// line that may have moved focus). Sent when it changed, and once more
    /// on the first frame `FOCUS_SETTLE` after the last command: the brain
    /// does not count a report that arrives sooner after a line that may have
    /// moved focus, and would never get a later one. Without it the
    /// gate cannot tell what Space or Return would press, so every typed
    /// space asked and a headless client refused it (public #3003, #1966).
    /// A report without `ax_focus` (nothing of the target has focus) clears
    /// the brain's last one. The pointer is not tracked here: it is sent as
    /// (0, 0), which the brain does not read (a request's pointer comes with
    /// the request).
    fn report_focus(&mut self, tree: &[AxNode], target: TargetBinding) -> Result<(), String> {
        let focus = privacy::focused_element(tree, target).map(|(role, title)| AxFocus {
            role,
            title,
            context: None,
            after_cmd: self.last_ran.clone(),
        });
        let settled = self.last_ran_at.is_none_or(|t| t.elapsed() >= FOCUS_SETTLE);
        let resend = !self.focus_settled && settled && focus.is_some();
        if self.reported_focus == focus && !resend {
            return Ok(());
        }
        self.reported_focus = focus;
        self.focus_settled = settled;
        let held = self.b.input.held();
        self.send_state(held, Point { x: 0.0, y: 0.0 }, None)
    }

    /// The CLI prints these once at exit, after releasing input.
    pub fn refusal_hints(&self) -> impl Iterator<Item = String> + '_ {
        self.refusals.iter().map(|r| format!("{}: {}", r.cmd_id, r.hint))
    }
}

/// Exit, an error or a panic: never leave a key or button down.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        let _ = self.release_input();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn events_merge_for_150ms_and_a_quiet_table_is_refreshed_every_3s() {
        let t0 = Instant::now();
        let just_before = |d: Duration| t0 + d - Duration::from_millis(1);
        assert!(!refresh_due(Some(t0), None, just_before(REFRESH_MERGE)));
        assert!(refresh_due(Some(t0), None, t0 + REFRESH_MERGE));
        assert!(!refresh_due(None, Some(t0), just_before(REFRESH_FALLBACK)));
        assert!(refresh_due(None, Some(t0), t0 + REFRESH_FALLBACK));
        // Nothing ever refreshed and no event: the first capture brings one.
        assert!(!refresh_due(None, None, t0 + REFRESH_FALLBACK));
    }

    #[test]
    fn a_refusal_hint_needs_one_unambiguous_input_family() {
        use crate::lines::parse;
        use crate::plan::plan;
        let m = Mapping {
            region: [0.0, 0.0, 10.0, 10.0],
            frame: [10, 10],
        };
        let planned = |l: &str| plan(&parse(l).unwrap(), &m).unwrap();
        assert_eq!(refusal_hint(&planned("click 1 1")), Some(POINTER_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned(r#"type "x""#)), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("press a")), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("wait 10")), None, "sleeps only");
        assert_eq!(refusal_hint(&[]), None, "nothing to post");
        let mixed = [planned("click 1 1"), planned("press a")].concat();
        assert_eq!(refusal_hint(&mixed), None, "both families: no guess");
    }
}
