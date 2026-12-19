//! The session worker thread.
//!
//! Owns the WebSocket client (`freefall-client-core`), the Windows backends
//! (`freefall-windows`), the low-level input monitor (Esc twice, takeover)
//! and the agent voice player. The UI sends [`UiCommand`]s over a channel and
//! receives [`SessionEvent`]s through a callback that marshals them onto the
//! UI event loop.

use std::collections::HashMap;
use std::path::Path;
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
    AudioChunk(Vec<u8>),
    AudioEnd,
    ListApps,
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
    Log(String),
}

pub type Emit = Box<dyn Fn(SessionEvent) + Send + 'static>;

pub fn spawn(emit: Emit) -> (Sender<UiCommand>, std::thread::JoinHandle<()>) {
    let (tx, rx) = channel();
    let handle = std::thread::Builder::new()
        .name("freefall-session".into())
        .spawn(move || worker(rx, emit))
        .expect("spawn session worker");
    (tx, handle)
}

fn worker(rx: Receiver<UiCommand>, emit: Emit) {
    // SAFETY: COM is initialized once on this thread for UI Automation and
    // Windows.Graphics.Capture. A failed init (already initialized) is fine.
    #[cfg(windows)]
    unsafe {
        let _ = windows::Win32::System::Com::CoInitializeEx(None, windows::Win32::System::Com::COINIT_MULTITHREADED);
    }
    let mut w = Worker::new(emit);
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
}

impl Worker {
    fn new(emit: Emit) -> Worker {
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
            UiCommand::PttStart => {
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
                self.ptt = true;
                self.emit(SessionEvent::Ptt {
                    recording: true,
                    error: None,
                });
            }
            UiCommand::AudioChunk(bytes) => {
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
                        Ok(p) => self.player = Some(p),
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
                    self.cmd_lines.insert(cmd.cmd_id.clone(), cmd.line.clone());
                    cmds.push((cmd.cmd_id.clone(), cmd.line.clone()));
                    if let Some(mut d) = draw_from_line(&cmd.line) {
                        if let Some(m) = self.run.as_ref().and_then(|r| r.client.latest_mapping()) {
                            d["mapping"] = serde_json::json!({"region": m.0, "frame": m.1});
                        }
                        self.emit(SessionEvent::Draw(d));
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
                if a.interrupted == Some(true)
                    && let Some(p) = &self.player
                {
                    p.stop();
                }
            }
            BrainEvent::InkDraw(d) => {
                let mut value = serde_json::to_value(&d).unwrap_or(Value::Null);
                if let Some(m) = self.run.as_ref().and_then(|r| r.client.latest_mapping()) {
                    value["mapping"] = serde_json::json!({"region": m.0, "frame": m.1});
                }
                self.emit(SessionEvent::Draw(value));
            }
            BrainEvent::SessionCreated(_) | BrainEvent::AxQuery(_) | BrainEvent::Other(_) => {}
        }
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

fn notes_of(notes: Option<&Value>) -> Vec<String> {
    match notes {
        Some(Value::Array(items)) => items.iter().filter_map(|v| v.as_str().map(str::to_string)).collect(),
        Some(Value::String(s)) => vec![s.clone()],
        _ => Vec::new(),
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
