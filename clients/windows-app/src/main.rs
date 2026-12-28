#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! Freefall for Windows: the desktop app.
//!
//! A tray app with a WebView2 popover (onboarding, settings, command box,
//! task steps, history), a floating confirmation card, a global push-to-talk
//! shortcut with microphone capture, agent voice playback, and the shared
//! Rust client core (`freefall-client-core`) with the real Windows backends
//! (capture, UI Automation, SendInput, low-level hooks) from
//! `freefall-windows`. The brain is the Python `serve` process this app
//! starts with a fresh owner token.

mod audio;
mod brain;
mod floating;
mod hotkey;
mod interaction;
mod overlay;
mod placement;
mod presentation_settings;
mod session;
mod settings;
mod tray;
mod tts;

use std::path::PathBuf;
use std::sync::mpsc::Sender;
use std::time::{Duration, Instant};

use freefall_client_core::protocol::Mode;
use serde::Serialize;
use serde_json::{Value, json};
use tao::dpi::{LogicalSize, PhysicalPosition};
use tao::event::{Event, WindowEvent};
use tao::event_loop::{ControlFlow, EventLoopBuilder, EventLoopProxy};
use tao::platform::windows::WindowBuilderExtWindows;
use tao::window::{Icon, WindowBuilder};
use wry::{WebView, WebViewBuilder};

use audio::Mic;
use brain::BrainHandle;
use hotkey::{Hotkey, HotkeyEvent, HotkeyMonitor};
use interaction::{ControlKind, InteractionEvent, Notice, Surface, TaskPhase, TaskView};
use session::{AppInfo, Configure, SessionEvent, TaskOp, UiCommand};
use settings::{KEY_ACCOUNTS, PROVIDERS, Settings, delete_key, set_launch_at_login, settings_for_ui, store_key};
use tray::{Tray, TrayEvent};

const MAIN_HTML: &str = include_str!("../ui/index.html");
const CONFIRM_HTML: &str = include_str!("../ui/confirm.html");
const OVERLAY_HTML: &str = include_str!("../ui/overlay.html");
const ICON_RGBA: &[u8] = include_bytes!("../assets/icon-48.rgba");
const ICON_PNG: &[u8] = include_bytes!("../assets/icon-64.png");

/// The loop's messages. `Clone` exists because tao clones the window target
/// that owns the proxy, not because a message is ever duplicated.
#[derive(Clone)]
enum MainMsg {
    Session(SessionEvent),
    Tray(TrayEvent),
    Hotkey(HotkeyEvent),
    /// The brain handle arrives here by reference-counted slot (`None` when
    /// cloning a message, which never happens).
    Brain(Option<std::sync::Arc<std::sync::Mutex<BrainHandle>>>, Option<String>),
    Watch,
    Ipc(Value),
    IpcConfirm(Value),
    IpcOverlay(Value),
    IpcFloating(Value),
    /// The auto-hide timer the reducer scheduled for a result notice.
    /// A scheduler wake tagged with the generation it was armed for.
    Tick(u64),
}

/// Run the effects a reduction asks for. The windows are touched only here,
/// never from the reducer: a render failure cannot change task or capture
/// state.
fn apply_effects(
    interaction: &mut interaction::Interaction,
    effects: Vec<interaction::Effect>,
    floating: &Option<floating::Floating>,
    main_window: &tao::window::Window,
    session_tx: &Sender<UiCommand>,
    speaker: &Option<tts::Speaker>,
) {
    use interaction::Effect;
    let idle_icon = interaction.settings().idle_visibility == presentation_settings::IdleVisibility::Icon;
    for effect in effects {
        match effect {
            Effect::ShowCapsule | Effect::HideToIcon | Effect::HideAll => {
                if let Some(f) = floating {
                    let surface = interaction.surface();
                    let _ = f.set_surface(surface, idle_icon);
                    position_floating_shell(f, main_window, surface, idle_icon);
                }
            }
            Effect::ShowQuick => {
                if let Some(f) = floating {
                    if let Err(e) = f.set_surface(Surface::QuickPanel, idle_icon) {
                        eprintln!("{e}");
                    } else {
                        position_floating_shell(f, main_window, Surface::QuickPanel, idle_icon);
                    }
                }
            }
            Effect::ShowManager => {
                main_window.set_visible(true);
                main_window.set_minimized(false);
                main_window.set_focus();
            }
            Effect::OpenConfirm | Effect::CloseConfirm => {
                // The confirmation card is owned by the existing confirm flow
                // (SessionEvent::Confirm / ConfirmDone); nothing here approves.
            }
            Effect::StopSpeaking => {
                let _ = session_tx.send(UiCommand::StopSpeaking);
                if let Some(sp) = speaker {
                    sp.stop();
                }
            }
            Effect::Send(cmd) => {
                let _ = session_tx.send(cmd);
            }
            Effect::TaskControl {
                task_id,
                revision,
                kind,
                instruction,
            } => {
                let op = match kind {
                    ControlKind::Pause => TaskOp::Pause,
                    ControlKind::Resume => TaskOp::Resume,
                    ControlKind::Cancel => TaskOp::Cancel,
                    ControlKind::Revise => TaskOp::Revise {
                        instruction: instruction.unwrap_or_default(),
                    },
                };
                let _ = session_tx.send(UiCommand::TaskControl { task_id, revision, op });
            }
            Effect::Refresh => {
                if let Some(f) = floating {
                    let snap = interaction::snapshot_stored(interaction, interaction.settings());
                    f.push(&snap);
                }
            }
        }
    }
    if let Some(slot) = DESKTOP_SLICE.get()
        && let Ok(mut slice) = slot.lock()
    {
        // The Manager's copy of the same facts: the reducer's state, not a
        // second one.
        let snap = interaction::snapshot_stored(interaction, interaction.settings());
        *slice = json!({
            "surface": snap.get("surface").cloned().unwrap_or(Value::Null),
            "mic": snap.get("mic").cloned().unwrap_or(Value::Null),
            "speech": snap.get("speech").cloned().unwrap_or(Value::Null),
            "task_phase": snap.get("task").and_then(|t| t.get("phase")).cloned().unwrap_or(Value::Null),
            "capabilities": snap.get("capabilities").cloned().unwrap_or(Value::Null),
        });
    }
}

/// The Manager's copy of the desktop slice; `apply_effects` writes it and the
/// snapshot reads it, so both windows show one truth.
static DESKTOP_SLICE: std::sync::OnceLock<std::sync::Mutex<Value>> = std::sync::OnceLock::new();

/// One cancellable auto-hide timer for the process (replaces a sleeper thread
/// per refresh). `arm` bumps the generation, so a stale wake that was already
/// in flight is ignored by the loop; `cancel` stops the one scheduler thread.
struct TickState {
    generation: u64,
    deadline: Option<Instant>,
    stop: bool,
}

struct TickScheduler {
    state: std::sync::Mutex<TickState>,
    cv: std::sync::Condvar,
}

impl TickScheduler {
    fn new() -> std::sync::Arc<TickScheduler> {
        std::sync::Arc::new(TickScheduler {
            state: std::sync::Mutex::new(TickState {
                generation: 0,
                deadline: None,
                stop: false,
            }),
            cv: std::sync::Condvar::new(),
        })
    }

    fn arm(&self, left: Option<Duration>) {
        if let Ok(mut st) = self.state.lock() {
            st.generation = st.generation.wrapping_add(1);
            st.deadline = left.map(|d| Instant::now() + d);
            self.cv.notify_all();
        }
    }

    fn cancel(&self) {
        if let Ok(mut st) = self.state.lock() {
            st.generation = st.generation.wrapping_add(1);
            st.deadline = None;
            st.stop = true;
            self.cv.notify_all();
        }
    }

    fn current(&self) -> u64 {
        self.state.lock().map(|s| s.generation).unwrap_or(0)
    }
}

static TICK_SCHEDULER: std::sync::OnceLock<std::sync::Arc<TickScheduler>> = std::sync::OnceLock::new();

/// Re-arm the single auto-hide timer when the reducer set one (or clear it).
fn schedule_tick(interaction: &interaction::Interaction) {
    if let Some(sched) = TICK_SCHEDULER.get() {
        sched.arm(interaction.auto_hide_left(Instant::now()));
    }
}

#[derive(Clone, Serialize)]
struct ConfirmUi {
    id: String,
    summary: String,
    countdown_s: f64,
}

#[derive(Clone, Serialize)]
struct TaskUi {
    id: String,
    title: String,
    state: String,
    notes: Vec<String>,
}

#[derive(Clone, Serialize)]
struct StepUi {
    cmd_id: String,
    line: String,
    ok: Option<bool>,
    error: Option<String>,
}

#[derive(Clone, Serialize)]
struct EntryUi {
    role: String,
    text: String,
}

#[derive(Clone, Serialize)]
struct TranscriptUi {
    role: String,
    text: String,
    is_final: bool,
}

struct UiState {
    settings: Settings,
    brain_state: String,
    brain_error: Option<String>,
    brain_notes: Vec<String>,
    session_phase: String,
    session_detail: String,
    verified: bool,
    disclosure: String,
    recipients: Vec<String>,
    consent: Option<Vec<String>>,
    confirm: Option<ConfirmUi>,
    live: bool,
    live_provider: Option<String>,
    live_error: Option<String>,
    transcripts: Vec<TranscriptUi>,
    ptt: bool,
    ptt_error: Option<String>,
    tasks: Vec<TaskUi>,
    current_task: Option<String>,
    steps: Vec<StepUi>,
    say: String,
    entries: Vec<EntryUi>,
    apps: Vec<AppInfo>,
    apps_loaded: bool,
    mic_available: bool,
    hotkey_label: String,
}

impl UiState {
    fn new(settings: Settings, mic_available: bool, hotkey_label: String) -> UiState {
        UiState {
            settings,
            brain_state: "starting".into(),
            brain_error: None,
            brain_notes: Vec::new(),
            session_phase: "waiting".into(),
            session_detail: "Starting the brain…".into(),
            verified: false,
            disclosure: String::new(),
            recipients: Vec::new(),
            consent: None,
            confirm: None,
            live: false,
            live_provider: None,
            live_error: None,
            transcripts: Vec::new(),
            ptt: false,
            ptt_error: None,
            tasks: Vec::new(),
            current_task: None,
            steps: Vec::new(),
            say: String::new(),
            entries: Vec::new(),
            apps: Vec::new(),
            apps_loaded: false,
            mic_available,
            hotkey_label,
        }
    }

    fn entry(&mut self, role: &str, text: impl Into<String>) {
        let text = text.into();
        if text.trim().is_empty() {
            return;
        }
        self.entries.push(EntryUi {
            role: role.into(),
            text,
        });
        if self.entries.len() > 120 {
            let drain = self.entries.len() - 120;
            self.entries.drain(..drain);
        }
    }

    fn snapshot(&self) -> Value {
        let providers: Vec<Value> = PROVIDERS
            .iter()
            .map(|p| {
                json!({
                    "id": p.id,
                    "name": p.name,
                    "vendor": p.vendor,
                    "default_model": p.default_model,
                    "key_env": p.key_env,
                    "key_hint": p.key_hint,
                    "scripted": p.scripted,
                    "key_saved": p.key_env.map(|e| settings::load_key(e).is_some()).unwrap_or(false),
                })
            })
            .collect();
        json!({
            "settings": settings_for_ui(&self.settings),
            "providers": providers,
            "brain": {
                "state": self.brain_state,
                "error": self.brain_error,
                "notes": self.brain_notes,
            },
            "session": {
                "phase": self.session_phase,
                "detail": self.session_detail,
                "verified": self.verified,
            },
            "disclosure": self.disclosure,
            "recipients": self.recipients,
            "consent": self.consent,
            "confirm": self.confirm,
            "live": {
                "on": self.live,
                "provider": self.live_provider,
                "error": self.live_error,
            },
            "transcripts": self.transcripts,
            "ptt": {"recording": self.ptt, "error": self.ptt_error},
            "tasks": self.tasks,
            "current_task": self.current_task,
            "steps": self.steps,
            "say": self.say,
            "entries": self.entries,
            "apps": self.apps,
            "apps_loaded": self.apps_loaded,
            "mic_available": self.mic_available,
            "hotkey": self.hotkey_label,
            "icon": icon_data_url(),
            // The Manager reads this slice for the desktop card and the
            // honest capability hints (contract section 8).
            "desktop": DESKTOP_SLICE
                .get()
                .and_then(|m| m.lock().ok().map(|v| v.clone()))
                .unwrap_or(Value::Null),
        })
    }
}

fn icon_data_url() -> String {
    static URL: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    URL.get_or_init(|| {
        const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        let mut out = String::from("data:image/png;base64,");
        let mut i = 0;
        while i + 2 < ICON_PNG.len() {
            let n = ((ICON_PNG[i] as u32) << 16) | ((ICON_PNG[i + 1] as u32) << 8) | ICON_PNG[i + 2] as u32;
            out.push(TABLE[(n >> 18) as usize & 63] as char);
            out.push(TABLE[(n >> 12) as usize & 63] as char);
            out.push(TABLE[(n >> 6) as usize & 63] as char);
            out.push(TABLE[n as usize & 63] as char);
            i += 3;
        }
        let left = ICON_PNG.len() - i;
        if left == 1 {
            let n = (ICON_PNG[i] as u32) << 16;
            out.push(TABLE[(n >> 18) as usize & 63] as char);
            out.push(TABLE[(n >> 12) as usize & 63] as char);
            out.push('=');
            out.push('=');
        } else if left == 2 {
            let n = ((ICON_PNG[i] as u32) << 16) | ((ICON_PNG[i + 1] as u32) << 8);
            out.push(TABLE[(n >> 18) as usize & 63] as char);
            out.push(TABLE[(n >> 12) as usize & 63] as char);
            out.push(TABLE[(n >> 6) as usize & 63] as char);
            out.push('=');
        }
        out
    })
    .clone()
}

fn push_main(webview: &WebView, state: &UiState, last: &mut String, ready: bool) {
    if !ready {
        return;
    }
    let json = state.snapshot().to_string();
    if *last == json {
        return;
    }
    *last = json.clone();
    let script = format!("window.__ff && window.__ff.state({json});");
    let _ = webview.evaluate_script(&script);
}

fn push_confirm(webview: &WebView, confirm: Option<&ConfirmUi>, ready: bool) {
    if !ready {
        return;
    }
    let payload = match confirm {
        Some(c) => json!({"show": true, "id": c.id, "summary": c.summary, "countdown_s": c.countdown_s}),
        None => json!({"show": false}),
    };
    let script = format!("window.__ffConfirm && window.__ffConfirm({});", payload);
    let _ = webview.evaluate_script(&script);
}

fn effective_mode(settings: &Settings) -> Mode {
    let requested = Mode::parse(&settings.mode).unwrap_or(Mode::DryRun);
    if settings.provider_def().scripted {
        return if requested == Mode::Guide {
            Mode::Guide
        } else {
            Mode::DryRun
        };
    }
    if requested == Mode::Drive && !settings.drive_consent {
        return if settings.private_app.trim().is_empty() {
            Mode::DryRun
        } else {
            Mode::Background
        };
    }
    if requested == Mode::Background && settings.private_app.trim().is_empty() {
        return Mode::DryRun;
    }
    requested
}

fn configure_for(settings: &Settings, brain: &BrainHandle) -> Configure {
    Configure {
        brain_url: brain.url.clone(),
        owner_token: brain.owner_token.clone(),
        mode: effective_mode(settings),
        private_app: settings.private_app.clone(),
        drive_consent: settings.drive_consent,
    }
}

fn start_brain_async(settings: Settings, proxy: EventLoopProxy<MainMsg>) {
    std::thread::Builder::new()
        .name("freefall-brain-start".into())
        .spawn(move || {
            let exe = std::env::current_exe().unwrap_or_else(|_| PathBuf::from("freefall.exe"));
            let result = match BrainHandle::start(&settings, &exe) {
                Ok(h) => (Some(std::sync::Arc::new(std::sync::Mutex::new(h))), None),
                Err(e) => (None, Some(e)),
            };
            let _ = proxy.send_event(MainMsg::Brain(result.0, result.1));
        })
        .ok();
}

fn icon_path() -> Option<PathBuf> {
    let mut candidates = Vec::new();
    if let Ok(exe) = std::env::current_exe()
        && let Some(dir) = exe.parent()
    {
        candidates.push(dir.join("freefall.ico"));
        candidates.push(dir.join("assets").join("freefall.ico"));
    }
    candidates.push(
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("assets")
            .join("freefall.ico"),
    );
    candidates.into_iter().find(|p| p.is_file())
}

fn round_corners(title: &str) {
    use windows::Win32::Graphics::Dwm::{
        DWM_WINDOW_CORNER_PREFERENCE, DWMWA_WINDOW_CORNER_PREFERENCE, DwmSetWindowAttribute,
    };
    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }
    let w = wide(title);
    // SAFETY: find the top-level window by its unique title and set the DWM
    // corner preference (Windows 11; fails harmlessly on older builds).
    unsafe {
        if let Ok(hwnd) = windows::Win32::UI::WindowsAndMessaging::FindWindowW(
            windows::core::PCWSTR::null(),
            windows::core::PCWSTR(w.as_ptr()),
        ) && !hwnd.0.is_null()
        {
            let pref = DWM_WINDOW_CORNER_PREFERENCE(2); // DWMWCP_ROUND
            let _ = DwmSetWindowAttribute(
                hwnd,
                DWMWA_WINDOW_CORNER_PREFERENCE,
                &pref as *const _ as *const std::ffi::c_void,
                std::mem::size_of::<DWM_WINDOW_CORNER_PREFERENCE>() as u32,
            );
        }
    }
}

/// Move/resize the overlay to the monitor of the drawing's authorized target
/// (or keep it on its current monitor when the target is not reported). The
/// HTML overlay receives the matching origin so its CSS conversion stays in
/// physical pixels on mixed-DPI and negative-coordinate displays.
fn fit_overlay_to_target(
    value: &Value,
    main_window: &tao::window::Window,
    overlay_window: &tao::window::Window,
    overlay_webview: &WebView,
    ov: &mut (i32, i32, i32, i32),
) {
    let Some(target) = overlay::target_rect(value) else {
        return;
    };
    let mons = monitor_infos(main_window);
    let primary = mons.iter().position(|m| m.primary).unwrap_or(0);
    let Some((_, b)) = placement::overlay_bounds(&mons, Some(target), None, primary) else {
        return;
    };
    let next = (b.x, b.y, b.w, b.h);
    if *ov == next {
        return;
    }
    *ov = next;
    overlay_window.set_outer_position(PhysicalPosition::new(b.x, b.y));
    overlay_window.set_inner_size(tao::dpi::PhysicalSize::new(b.w.max(1) as u32, b.h.max(1) as u32));
    let _ = overlay_webview.evaluate_script(&format!(
        "window.__overlay && window.__overlay.setOrigin([{},{}]);",
        b.x, b.y
    ));
}

/// The physical rectangles of every monitor (`rcMonitor` and `rcWork`) plus
/// the effective DPI, read once per placement. tao 0.38 exposes position and
/// size only, so the work area (taskbar, app bars) comes from Win32: the same
/// monitor list judging the geometry is the one the shell is placed on.
fn monitor_infos(window: &tao::window::Window) -> Vec<placement::MonitorInfo> {
    use windows::Win32::Foundation::RECT;
    use windows::Win32::Graphics::Gdi::{
        EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITOR_DEFAULTTONEAREST, MONITORINFO, MonitorFromPoint,
        MonitorFromWindow,
    };
    use windows::Win32::UI::HiDpi::GetDpiForMonitor;
    use windows::Win32::UI::WindowsAndMessaging::MONITORINFOF_PRIMARY;

    fn wide(s: &std::ffi::OsStr) -> Vec<u16> {
        use std::os::windows::ffi::OsStrExt;
        s.encode_wide().chain(std::iter::once(0)).collect()
    }

    fn info_of(mon: HMONITOR, primary_hint: bool) -> Option<placement::MonitorInfo> {
        let mut mi = MONITORINFO {
            cbSize: std::mem::size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        // SAFETY: `mi` is a valid out-parameter with cbSize set.
        if unsafe { GetMonitorInfoW(mon, &mut mi) }.as_bool() == false {
            return None;
        }
        let mut dpi_x = 96u32;
        let mut dpi_y = 96u32;
        // SAFETY: valid handle and out-parameters; MDT_EFFECTIVE_DPI = 0.
        let _ = unsafe {
            GetDpiForMonitor(
                mon,
                windows::Win32::UI::HiDpi::MDT_EFFECTIVE_DPI,
                &mut dpi_x,
                &mut dpi_y,
            )
        };
        let rect = |r: RECT| placement::Rect::new(r.left, r.top, r.right - r.left, r.bottom - r.top);
        Some(placement::MonitorInfo {
            // The bounds are stable for a given display arrangement and need
            // no wide-string conversion of MONITORINFOEXW.
            id: format!(
                "{},{},{}x{}",
                mi.rcMonitor.left,
                mi.rcMonitor.top,
                mi.rcMonitor.right - mi.rcMonitor.left,
                mi.rcMonitor.bottom - mi.rcMonitor.top
            ),
            work: rect(mi.rcWork),
            scale: (dpi_x as f64 / 96.0).clamp(0.5, 4.0),
            primary: primary_hint || (mi.dwFlags & MONITORINFOF_PRIMARY) != 0,
            bounds: rect(mi.rcMonitor),
        })
    }

    let mut out: Vec<placement::MonitorInfo> = Vec::new();
    // SAFETY: the callback only pushes owned data; lparam points at `out`.
    unsafe extern "system" fn cb(
        mon: HMONITOR,
        _dc: HDC,
        _r: *mut RECT,
        data: windows::Win32::Foundation::LPARAM,
    ) -> windows::core::BOOL {
        let out = unsafe { &mut *(data.0 as *mut Vec<placement::MonitorInfo>) };
        if let Some(m) = info_of(mon, false) {
            out.push(m);
        }
        windows::core::BOOL::from(true)
    }
    // SAFETY: `out` outlives the enumeration; the closure type matches.
    unsafe {
        let _ = EnumDisplayMonitors(
            None,
            None,
            Some(cb),
            windows::Win32::Foundation::LPARAM(&mut out as *mut _ as isize),
        );
    }
    if out.is_empty() {
        // Fall back to the window's own monitor, then the primary.
        // SAFETY: valid window handle; MONITOR_DEFAULTTONEAREST returns the
        // nearest monitor even for an off-screen window.
        let hwnd = windows::Win32::Foundation::HWND(
            tao::platform::windows::WindowExtWindows::hwnd(window) as *mut core::ffi::c_void
        );
        let mon = unsafe { MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST) };
        if let Some(m) = info_of(mon, true) {
            out.push(m);
        }
        let _ = MonitorFromPoint;
    }
    out
}

/// After a drag the shell reports where it ended up; this turns that into a
/// persisted anchor (monitor id + normalised position) so the next start puts
/// it back. A save is skipped when the position did not move.
fn save_floating_anchor(
    window: &tao::window::Window,
    settings: &mut Settings,
    rect: placement::Rect,
    last: &mut Option<(i32, i32)>,
) {
    if *last == Some((rect.x, rect.y)) {
        return;
    }
    *last = Some((rect.x, rect.y));
    let mons = monitor_infos(window);
    if mons.is_empty() {
        return;
    }
    // The drag's physical rect already includes DPI; convert it to the real
    // monitor + normalized anchor instead of passing physical size as DIP.
    if let Some(anchor) = placement::anchor_from_rect(&mons, rect) {
        settings.floating_anchor = anchor.clone();
        set_float_anchor(anchor);
        let _ = settings.save();
    }
}

/// The latest floating anchor for the shell placed by `apply_effects`.
static FLOAT_ANCHOR: std::sync::OnceLock<std::sync::Mutex<placement::Anchor>> = std::sync::OnceLock::new();

fn set_float_anchor(anchor: placement::Anchor) {
    if let Some(slot) = FLOAT_ANCHOR.get()
        && let Ok(mut held) = slot.lock()
    {
        *held = anchor;
    }
}

fn current_float_anchor() -> placement::Anchor {
    FLOAT_ANCHOR
        .get()
        .and_then(|slot| slot.lock().ok().map(|a| a.clone()))
        .unwrap_or_default()
}

/// Position the floating shell for the surface the reducer chose: icon or
/// capsule sized in DIP at the current monitor scale, or the quick panel via
/// `place_quick`. Uses the real monitor work areas and the saved anchor, and
/// never places outside them.
fn position_floating_shell(
    f: &floating::Floating,
    main_window: &tao::window::Window,
    surface: interaction::Surface,
    icon_allowed: bool,
) {
    let mons = monitor_infos(main_window);
    if mons.is_empty() {
        return;
    }
    let primary = mons.iter().position(|m| m.primary).unwrap_or(0);
    let anchor = current_float_anchor();
    match surface {
        interaction::Surface::Icon if icon_allowed => {
            let dip = (floating::ICON_DIP.0 as f64, floating::ICON_DIP.1 as f64);
            let p = placement::place_floating(&mons, None, None, primary, dip, &anchor, &[]);
            let scale = placement::scale_at(&mons, p.monitor_index);
            f.position_primary(
                p.origin.0,
                p.origin.1,
                (dip.0 * scale).round().max(1.0) as u32,
                (dip.1 * scale).round().max(1.0) as u32,
            );
        }
        interaction::Surface::Capsule => {
            let dip = (floating::CAPSULE_DIP.0 as f64, floating::CAPSULE_DIP.1 as f64);
            let p = placement::place_floating(&mons, None, None, primary, dip, &anchor, &[]);
            let scale = placement::scale_at(&mons, p.monitor_index);
            f.position_primary(
                p.origin.0,
                p.origin.1,
                (dip.0 * scale).round().max(1.0) as u32,
                (dip.1 * scale).round().max(1.0) as u32,
            );
        }
        interaction::Surface::QuickPanel => {
            let dip = (floating::QUICK_DIP.0 as f64, floating::QUICK_DIP.1 as f64);
            let q = placement::place_quick(&mons, None, None, primary, dip, &anchor, &[]);
            f.position_quick(q.origin.0, q.origin.1, q.size.0.max(1) as u32, q.size.1.max(1) as u32);
        }
        _ => {}
    }
}

/// Quick panel placement for the tray/IPC open path.
fn place_quick_panel(window: &tao::window::Window) -> placement::QuickPlacement {
    let mons = monitor_infos(window);
    let primary = mons.iter().position(|m| m.primary).unwrap_or(0);
    let anchor = current_float_anchor();
    placement::place_quick(
        &mons,
        None,
        None,
        primary,
        (floating::QUICK_DIP.0 as f64, floating::QUICK_DIP.1 as f64),
        &anchor,
        &[],
    )
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let start_minimized = args.iter().any(|a| a == "--minimized" || a == "--hidden");

    // Single instance: a second launch shows the running window and exits.
    let _instance = match tray::lock_single_instance() {
        Some(lock) => lock,
        None => {
            if !tray::signal_existing() {
                tray::message_box(
                    "Freefall",
                    "Freefall is already running. Look for the leaf icon in the system tray.",
                );
            }
            return;
        }
    };

    // Per-monitor DPI awareness (physical pixels everywhere). COM on this
    // (UI) thread is left to tao, which initializes it as STA for drag and
    // drop; the session worker initializes COM as MTA on its own thread.
    // SAFETY: process-wide DPI setting before any window is created.
    unsafe {
        let _ = windows::Win32::UI::HiDpi::SetProcessDpiAwarenessContext(
            windows::Win32::UI::HiDpi::DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
        );
    }

    let settings = Settings::load();
    let hotkey_label = Hotkey::parse(&settings.hotkey)
        .map(|h| h.label())
        .unwrap_or_else(|_| settings.hotkey.clone());

    let event_loop = EventLoopBuilder::<MainMsg>::with_user_event().build();
    let proxy = event_loop.create_proxy();

    // One cancellable scheduler thread owns the auto-hide deadline; each arm
    // bumps a generation so a stale wake is ignored by the loop.
    let scheduler = TickScheduler::new();
    let _ = TICK_SCHEDULER.set(scheduler.clone());
    {
        let p = proxy.clone();
        let sched = scheduler.clone();
        std::thread::Builder::new()
            .name("freefall-tick".into())
            .spawn(move || {
                let mut st = match sched.state.lock() {
                    Ok(st) => st,
                    Err(_) => return,
                };
                loop {
                    if st.stop {
                        return;
                    }
                    let gen_id = match st.deadline {
                        None => {
                            st = match sched.cv.wait(st) {
                                Ok(g) => g,
                                Err(_) => return,
                            };
                            continue;
                        }
                        Some(deadline) => {
                            let now = Instant::now();
                            if now < deadline {
                                let wait = deadline.saturating_duration_since(now);
                                let (g, _) = match sched.cv.wait_timeout(st, wait) {
                                    Ok((g, _)) => (g, ()),
                                    Err(_) => return,
                                };
                                st = g;
                                continue;
                            }
                            st.deadline = None;
                            st.generation
                        }
                    };
                    drop(st);
                    if p.send_event(MainMsg::Tick(gen_id)).is_err() {
                        return;
                    }
                    st = match sched.state.lock() {
                        Ok(st) => st,
                        Err(_) => return,
                    };
                }
            })
            .ok();
    }

    // Tray icon and its menu.
    let mut tray_icon: Option<Tray> = tray::Tray::start(icon_path().as_deref(), {
        let p = proxy.clone();
        move |ev| {
            let _ = p.send_event(MainMsg::Tray(ev));
        }
    })
    .ok();

    // Global push-to-talk shortcut.
    let mut hotkey_monitor = start_hotkey(&settings.hotkey, proxy.clone());

    // Session worker.
    let (session_tx, _session_join) = session::spawn(Box::new({
        let p = proxy.clone();
        move |ev| {
            let _ = p.send_event(MainMsg::Session(ev));
        }
    }));

    // Microphone (built paused; PTT and Live play/pause it).
    let mic: Option<Mic> = {
        let tx = session_tx.clone();
        // The level tap feeds the worker, which throttles it to ~15 Hz; no
        // PCM ever reaches a WebView (contract section 7).
        let level_tx = session_tx.clone();
        match Mic::new_with_level(
            move |chunk| {
                let _ = tx.send(UiCommand::AudioChunk(chunk));
            },
            move |level| {
                let _ = level_tx.send(UiCommand::MicLevel(level));
            },
        ) {
            Ok(m) => Some(m),
            Err(e) => {
                eprintln!("microphone: {e}");
                None
            }
        }
    };
    let mic_available = mic.is_some();

    // Brain (started in the background so the window appears at once).
    start_brain_async(settings.clone(), proxy.clone());

    // Watchdog: brain notes/exits every half second.
    {
        let p = proxy.clone();
        std::thread::Builder::new()
            .name("freefall-watch".into())
            .spawn(move || {
                loop {
                    std::thread::sleep(Duration::from_millis(500));
                    if p.send_event(MainMsg::Watch).is_err() {
                        break;
                    }
                }
            })
            .ok();
    }

    let window_icon = Icon::from_rgba(ICON_RGBA.to_vec(), 48, 48).ok();

    // Main popover window (frameless dark card like the Mac app).
    // V1.2: after onboarding the app starts with no big window; first-run
    // setup and an explicit --minimized-free start stay visible.
    let start_hidden = start_minimized || (settings.onboarded && settings.start_in_background);
    let main_window = WindowBuilder::new()
        .with_title("Freefall")
        .with_inner_size(LogicalSize::new(860.0, 660.0))
        .with_min_inner_size(LogicalSize::new(760.0, 560.0))
        .with_resizable(true)
        .with_decorations(false)
        .with_visible(!start_hidden)
        .with_always_on_top(settings.always_on_top)
        .with_window_icon(window_icon.clone())
        .build(&event_loop)
        .expect("main window");
    round_corners("Freefall");

    let main_webview = WebViewBuilder::new()
        .with_html(MAIN_HTML)
        .with_devtools(cfg!(debug_assertions))
        .with_ipc_handler({
            let p = proxy.clone();
            move |req| {
                if let Ok(v) = serde_json::from_str::<Value>(req.body()) {
                    let _ = p.send_event(MainMsg::Ipc(v));
                }
            }
        })
        .build(&main_window)
        .expect("main webview");

    // Floating confirmation card (shown only while a confirmation waits).
    let confirm_window = WindowBuilder::new()
        .with_title("Freefall Confirmation")
        .with_inner_size(LogicalSize::new(480.0, 176.0))
        .with_resizable(false)
        .with_decorations(false)
        .with_visible(false)
        .with_always_on_top(true)
        .with_window_icon(window_icon.clone())
        .build(&event_loop)
        .expect("confirm window");
    round_corners("Freefall Confirmation");
    let confirm_webview = WebViewBuilder::new()
        .with_html(CONFIRM_HTML)
        .with_ipc_handler({
            let p = proxy.clone();
            move |req| {
                if let Ok(v) = serde_json::from_str::<Value>(req.body()) {
                    let _ = p.send_event(MainMsg::IpcConfirm(v));
                }
            }
        })
        .build(&confirm_window)
        .expect("confirm webview");

    // Transparent, click-through overlay covering the monitor of the
    // authorized target (or the primary display): the companion pointer and
    // the brain's drawings. Excluded from screen captures and never
    // focusable; when capture exclusion cannot be verified it stays hidden.
    let mons_at_start = monitor_infos(&main_window);
    let primary_at_start = mons_at_start.iter().position(|m| m.primary).unwrap_or(0);
    let mut ov = placement::overlay_bounds(&mons_at_start, None, None, primary_at_start)
        .map(|(_, b)| (b.x, b.y, b.w, b.h))
        .unwrap_or((0, 0, 1920, 1080));
    let overlay_window = WindowBuilder::new()
        .with_title("Freefall Overlay")
        .with_inner_size(tao::dpi::PhysicalSize::new(ov.2.max(1) as u32, ov.3.max(1) as u32))
        .with_position(PhysicalPosition::new(ov.0, ov.1))
        .with_resizable(false)
        .with_decorations(false)
        .with_transparent(true)
        .with_visible(false)
        .with_always_on_top(true)
        .with_focusable(false)
        .with_skip_taskbar(true)
        .build(&event_loop)
        .expect("overlay window");
    let _ = overlay_window.set_ignore_cursor_events(true);
    let overlay_exclude = std::env::var_os("FREEFALL_OVERLAY_CAPTURABLE").is_none();
    let mut overlay_safe = overlay::setup_overlay_window(&overlay_window, overlay_exclude)
        .map_err(|e| eprintln!("overlay: {e}"))
        .is_ok();
    if overlay_safe && overlay_exclude && !overlay::window_is_capture_excluded(&overlay_window) {
        overlay_safe = false;
        eprintln!("overlay: capture exclusion is not active; the overlay stays hidden");
    }
    let overlay_webview = WebViewBuilder::new()
        .with_html(OVERLAY_HTML)
        .with_transparent(true)
        .with_ipc_handler({
            let p = proxy.clone();
            move |req| {
                if let Ok(v) = serde_json::from_str::<Value>(req.body()) {
                    let _ = p.send_event(MainMsg::IpcOverlay(v));
                }
            }
        })
        .build(&overlay_window)
        .expect("overlay webview");

    // The floating shell (icon / capsule / quick panel), built hidden. Its IPC
    // arrives as MainMsg::IpcFloating; nothing here starts capture or a task.
    let floating = floating::Floating::build(&event_loop, window_icon.clone(), proxy.clone()).ok();
    if floating.is_none() {
        eprintln!("floating shell unavailable: the Manager and tray stay usable");
    }
    let presentation = presentation_settings::PresentationSettings::from_json(&settings_for_ui(&settings));
    let mut interaction = interaction::Interaction::with_settings(presentation.clone());
    let _ = FLOAT_ANCHOR.set(std::sync::Mutex::new(settings.floating_anchor.clone()));

    let mut state = UiState::new(settings.clone(), mic_available, hotkey_label);
    let mut brain: Option<std::sync::Arc<std::sync::Mutex<BrainHandle>>> = None;
    let mut ui_ready = false;
    let mut confirm_ready = false;
    let mut last_json = String::new();
    let mut ptt_active = false;
    let mut ptt_start = Instant::now();
    let mut live_on = false;
    let mut speaker: Option<tts::Speaker> = None;
    let mut overlay_ready = false;
    let mut overlay_queue: Vec<Value> = Vec::new();
    let mut overlay_visible = false;

    let mut show_feedback = state.settings.show_screen_feedback;
    let mut last_anchor: Option<(i32, i32)> = None;

    event_loop.run(move |event, _target, control_flow| {
        *control_flow = ControlFlow::Wait;
        match event {
            Event::WindowEvent { window_id, event, .. } => {
                // The floating shell gets first refusal: close requests hide,
                // a quick panel that lost focus hides, DPI changes resize.
                if let Some(f) = &floating
                    && f.handle_window_event(window_id, &event)
                {
                    return;
                }
                if window_id == main_window.id() && matches!(event, WindowEvent::CloseRequested) {
                    // Closing the window keeps Freefall in the tray.
                    main_window.set_visible(false);
                }
            }
            Event::UserEvent(msg) => {
                match msg {
                    MainMsg::Tick(gen_id) => {
                        // A wake armed for an older deadline is dropped; the
                        // reducer also no-ops if no deadline is due.
                        let current = TICK_SCHEDULER.get().map(|s| s.current()).unwrap_or(gen_id);
                        if gen_id == current {
                            let reduction =
                                interaction.reduce_at(InteractionEvent::Tick(Instant::now()), Instant::now());
                            apply_effects(
                                &mut interaction,
                                reduction.effects,
                                &floating,
                                &main_window,
                                &session_tx,
                                &speaker,
                            );
                            schedule_tick(&interaction);
                            push_main(&main_webview, &state, &mut last_json, ui_ready);
                        }
                    }
                    MainMsg::Brain(Some(slot), _) => {
                        let notes = slot.lock().map(|h| h.notes.clone()).unwrap_or_default();
                        brain = Some(slot);
                        state.brain_state = "ready".into();
                        state.brain_error = None;
                        state.brain_notes = notes;
                        if let Some(b) = &brain {
                            let Ok(b) = b.lock() else { return };
                            let cfg = configure_for(&state.settings, &b);
                            let _ = session_tx.send(UiCommand::Configure(cfg));
                        }
                    }
                    MainMsg::Brain(None, None) => {}
                    MainMsg::Brain(_, Some(e)) => {
                        brain = None;
                        state.brain_state = "error".into();
                        state.brain_error = Some(e);
                        state.session_detail = "Brain not available".into();
                    }
                    MainMsg::Watch => {
                        if ptt_active
                            && (ptt_start.elapsed() >= Duration::from_secs(120)
                                || mic.as_ref().is_some_and(Mic::failed))
                        {
                            ptt_active = false;
                            if let Some(m) = &mic {
                                m.stop();
                            }
                            let _ = session_tx.send(UiCommand::CancelRecording);
                        }
                        let mut stopped = None;
                        if let Some(slot) = brain.as_ref()
                            && let Ok(mut b) = slot.lock()
                        {
                            let notes = b.refresh_notes();
                            if notes != state.brain_notes {
                                state.brain_notes = notes;
                            }
                            stopped = b.exited();
                        }
                        if let Some(why) = stopped {
                            brain = None;
                            state.brain_state = "error".into();
                            state.brain_error = Some(why);
                            state.session_detail = "The brain stopped".into();
                        }
                    }
                    MainMsg::Session(ev) => match ev {
                        SessionEvent::Status {
                            phase,
                            detail,
                            verified,
                        } => {
                            state.session_phase = phase;
                            state.session_detail = detail;
                            state.verified = verified;
                        }
                        SessionEvent::Disclosure { line, recipients } => {
                            state.disclosure = line;
                            state.recipients = recipients;
                        }
                        SessionEvent::ConsentNeeded { recipients } => {
                            state.consent = Some(recipients);
                            main_window.set_visible(true);
                            main_window.set_focus();
                        }
                        SessionEvent::Task {
                            id,
                            state: tstate,
                            title,
                            notes,
                        } => {
                            if let Some(t) = state.tasks.iter_mut().find(|t| t.id == id) {
                                t.title = title;
                                t.state = tstate.clone();
                                t.notes = notes;
                            } else {
                                state.tasks.push(TaskUi {
                                    id: id.clone(),
                                    title,
                                    state: tstate.clone(),
                                    notes,
                                });
                                if state.tasks.len() > 30 {
                                    let drain = state.tasks.len() - 30;
                                    state.tasks.drain(..drain);
                                }
                            }
                            if tstate == "active" || tstate == "queued" {
                                state.current_task = Some(id);
                            }
                        }
                        SessionEvent::Label { label, detail } => {
                            if let Some(d) = detail {
                                state.session_detail = d;
                            } else if matches!(label.as_str(), "Paused" | "Listening" | "Waiting") {
                                state.session_detail = label;
                            }
                        }
                        SessionEvent::Commands { cmds } => {
                            for (cmd_id, line) in cmds {
                                state.steps.push(StepUi {
                                    cmd_id,
                                    line,
                                    ok: None,
                                    error: None,
                                });
                            }
                        }
                        SessionEvent::Result {
                            cmd_id,
                            line,
                            ok,
                            error,
                        } => {
                            if let Some(step) = state.steps.iter_mut().rev().find(|s| s.cmd_id == cmd_id) {
                                step.ok = Some(ok);
                                step.error = error;
                                if step.line.is_empty()
                                    && let Some(l) = line
                                {
                                    step.line = l;
                                }
                            } else {
                                state.steps.push(StepUi {
                                    cmd_id,
                                    line: line.unwrap_or_default(),
                                    ok: Some(ok),
                                    error,
                                });
                            }
                        }
                        SessionEvent::Say(text) => {
                            state.say = text.clone();
                            state.entry("say", text.clone());
                            if state.settings.voice_replies && !state.live {
                                if speaker.is_none() {
                                    match tts::Speaker::new() {
                                        Ok(sp) => {
                                            let p_tts = proxy.clone();
                                            sp.set_listener(Box::new(move |st| {
                                                let ev = match st {
                                                    tts::TtsState::Playing => SessionEvent::SpeechState {
                                                        playing: true,
                                                        interrupted: false,
                                                    },
                                                    tts::TtsState::Completed => SessionEvent::SpeechState {
                                                        playing: false,
                                                        interrupted: false,
                                                    },
                                                    tts::TtsState::Stopped => SessionEvent::SpeechState {
                                                        playing: false,
                                                        interrupted: true,
                                                    },
                                                    tts::TtsState::Unknown => SessionEvent::SpeechState {
                                                        playing: false,
                                                        interrupted: false,
                                                    },
                                                };
                                                let _ = p_tts.send_event(MainMsg::Session(ev));
                                            }));
                                            speaker = Some(sp);
                                        }
                                        Err(e) => state.entry("log", format!("voice replies: {e}")),
                                    }
                                }
                                if let Some(sp) = &speaker {
                                    sp.speak(&text);
                                }
                            }
                        }
                        SessionEvent::Error { code, message } => {
                            state.entry("error", format!("{message} ({code})"));
                        }
                        SessionEvent::Confirm {
                            confirm_id,
                            summary,
                            countdown_s,
                        } => {
                            state.confirm = Some(ConfirmUi {
                                id: confirm_id,
                                summary,
                                countdown_s,
                            });
                            let mons = monitor_infos(&main_window);
                            let primary = mons.iter().position(|m| m.primary).unwrap_or(0);
                            let (x, y) = placement::place_confirm(&mons, primary, (480.0, 176.0), 72.0);
                            confirm_window.set_outer_position(PhysicalPosition::new(x, y));
                            confirm_window.set_visible(true);
                            confirm_window.set_focus();
                            push_confirm(&confirm_webview, state.confirm.as_ref(), confirm_ready);
                        }
                        SessionEvent::ConfirmDone {
                            confirm_id,
                            approved,
                            timed_out,
                        } => {
                            if state.confirm.as_ref().is_some_and(|c| c.id == confirm_id) {
                                state.confirm = None;
                                confirm_window.set_visible(false);
                                push_confirm(&confirm_webview, None, confirm_ready);
                                if timed_out {
                                    state.entry("system", "Confirmation timed out: denied.");
                                } else if approved {
                                    state.entry("system", "Approved.");
                                } else {
                                    state.entry("system", "Declined.");
                                }
                            }
                        }
                        SessionEvent::Live { on, provider, error } => {
                            state.live = on;
                            state.live_provider = provider;
                            state.live_error = error.clone();
                            if let Some(e) = error {
                                state.entry("error", e);
                            }
                            if !on && live_on {
                                if let Some(m) = &mic {
                                    m.stop();
                                }
                            }
                            live_on = on;
                        }
                        SessionEvent::Transcript { role, text, is_final } => {
                            state.transcripts.push(TranscriptUi { role, text, is_final });
                            if state.transcripts.len() > 40 {
                                let drain = state.transcripts.len() - 40;
                                state.transcripts.drain(..drain);
                            }
                        }
                        SessionEvent::Apps(apps) => {
                            state.apps = apps;
                            state.apps_loaded = true;
                        }
                        SessionEvent::Stopped { by_user } => {
                            if overlay_ready {
                                let _ =
                                    overlay_webview.evaluate_script("window.__overlay && window.__overlay.clear();");
                            }
                            if let Some(sp) = &speaker {
                                sp.stop();
                            }
                            if by_user {
                                state.entry("system", "Stopped.");
                            }
                            state.ptt = false;
                            state.live = false;
                            ptt_active = false;
                            live_on = false;
                            if let Some(m) = &mic {
                                m.stop();
                            }
                        }
                        SessionEvent::Ptt { recording, error } => {
                            state.ptt = recording;
                            state.ptt_error = error.clone();
                            if let Some(e) = error {
                                state.entry("error", format!("Microphone: {e}"));
                                ptt_active = false;
                                if let Some(m) = &mic {
                                    m.stop();
                                }
                            }
                        }
                        SessionEvent::Draw(mut value) => {
                            let clear = value.get("shape").and_then(Value::as_str) == Some("clear");
                            if !clear {
                                fit_overlay_to_target(&value, &main_window, &overlay_window, &overlay_webview, &mut ov);
                                if let Some(obj) = value.as_object_mut() {
                                    obj.insert("origin".into(), json!([ov.0, ov.1]));
                                }
                            }
                            if overlay_ready && overlay_safe {
                                if !clear && !overlay_visible {
                                    overlay_window.set_visible(true);
                                    overlay_visible = true;
                                }
                                let script = if clear {
                                    "window.__overlay && window.__overlay.clear();".to_string()
                                } else {
                                    format!("window.__overlay && window.__overlay.add({value});")
                                };
                                let _ = overlay_webview.evaluate_script(&script);
                            } else if !clear && overlay_safe {
                                overlay_queue.push(value);
                            }
                        }
                        SessionEvent::Log(line) => {
                            state.entry("log", line);
                        }
                        // V1.2 desktop interaction: live facts, each reduced into
                        // the one floating-state snapshot (contract section 4).
                        SessionEvent::MicLevel(level) => {
                            let reduction = interaction.reduce_at(InteractionEvent::Level(level), Instant::now());
                            apply_effects(
                                &mut interaction,
                                reduction.effects,
                                &floating,
                                &main_window,
                                &session_tx,
                                &speaker,
                            );
                            schedule_tick(&interaction);
                        }
                        SessionEvent::SpeechState { playing, interrupted } => {
                            let speech = if playing {
                                interaction::Speech::Playing
                            } else if interrupted {
                                interaction::Speech::Interrupting
                            } else {
                                interaction::Speech::Silent
                            };
                            {
                                let reduction = interaction.reduce_at(InteractionEvent::Speech(speech), Instant::now());
                                apply_effects(
                                    &mut interaction,
                                    reduction.effects,
                                    &floating,
                                    &main_window,
                                    &session_tx,
                                    &speaker,
                                );
                                schedule_tick(&interaction);
                            }
                        }
                        SessionEvent::CaptureState { streaming, scope } => {
                            let reduction = interaction.reduce_at(
                                InteractionEvent::Screen {
                                    state: if streaming {
                                        interaction::Screen::Streaming
                                    } else if scope.is_some() {
                                        interaction::Screen::Authorized
                                    } else {
                                        interaction::Screen::Off
                                    },
                                    scope_label: scope.clone(),
                                },
                                Instant::now(),
                            );
                            apply_effects(
                                &mut interaction,
                                reduction.effects,
                                &floating,
                                &main_window,
                                &session_tx,
                                &speaker,
                            );
                            schedule_tick(&interaction);
                        }
                        SessionEvent::TaskState {
                            id,
                            revision,
                            phase,
                            title,
                            verified_count,
                            total,
                        } => {
                            let mapped = interaction::phase_from_str(&phase);
                            if mapped == TaskPhase::Idle && matches!(phase.as_str(), "stopped" | "cancelled") {
                                {
                                    let reduction = interaction.reduce_at(
                                        InteractionEvent::TaskClosed {
                                            id: id.clone(),
                                            phase: TaskPhase::Idle,
                                        },
                                        Instant::now(),
                                    );
                                    apply_effects(
                                        &mut interaction,
                                        reduction.effects,
                                        &floating,
                                        &main_window,
                                        &session_tx,
                                        &speaker,
                                    );
                                    schedule_tick(&interaction);
                                }
                            } else {
                                {
                                    let reduction = interaction.reduce_at(
                                        InteractionEvent::Task(TaskView {
                                            id,
                                            revision: Some(revision),
                                            phase: mapped,
                                            title,
                                            verified_count,
                                            total,
                                            source: interaction::TaskSource::Session,
                                        }),
                                        Instant::now(),
                                    );
                                    apply_effects(
                                        &mut interaction,
                                        reduction.effects,
                                        &floating,
                                        &main_window,
                                        &session_tx,
                                        &speaker,
                                    );
                                    schedule_tick(&interaction);
                                }
                            }
                        }
                        SessionEvent::TaskControl {
                            task_id,
                            revision,
                            kind,
                            accepted,
                            error,
                            phase: _,
                        } => {
                            let kind = match kind.as_str() {
                                "pause" => Some(ControlKind::Pause),
                                "resume" => Some(ControlKind::Resume),
                                "revise" => Some(ControlKind::Revise),
                                "cancel" => Some(ControlKind::Cancel),
                                _ => None,
                            };
                            if let Some(kind) = kind {
                                {
                                    let reduction = interaction.reduce_at(
                                        InteractionEvent::ControlAck {
                                            task_id,
                                            revision,
                                            kind,
                                            accepted,
                                            error,
                                        },
                                        Instant::now(),
                                    );
                                    apply_effects(
                                        &mut interaction,
                                        reduction.effects,
                                        &floating,
                                        &main_window,
                                        &session_tx,
                                        &speaker,
                                    );
                                    schedule_tick(&interaction);
                                }
                            }
                        }
                        SessionEvent::Capabilities {
                            pause,
                            resume,
                            revise,
                            cancel,
                            target_tracking,
                        } => {
                            let caps = interaction::Capabilities {
                                pause,
                                resume,
                                revise,
                                cancel,
                                target_tracking,
                            };
                            let r = interaction::set_capabilities(&mut interaction, caps);
                            apply_effects(
                                &mut interaction,
                                r.effects,
                                &floating,
                                &main_window,
                                &session_tx,
                                &speaker,
                            );
                        }
                        SessionEvent::Overlay(cmd) => {
                            // Path 2: absolute-pixel annotations. Without the
                            // feedback setting on, nothing is drawn (capture is
                            // untouched).
                            if show_feedback {
                                use session::OverlayCommand as Oc;
                                let value = match cmd {
                                    Oc::Upsert(v) => Some(v),
                                    Oc::Remove(id) => Some(json!({"op": "remove", "annotation_id": id})),
                                    Oc::Clear { generation, seq } => {
                                        Some(json!({"op": "clear", "generation": generation, "seq": seq}))
                                    }
                                };
                                if let Some(mut value) = value
                                    && overlay_ready
                                    && overlay_safe
                                {
                                    fit_overlay_to_target(
                                        &value,
                                        &main_window,
                                        &overlay_window,
                                        &overlay_webview,
                                        &mut ov,
                                    );
                                    if let Some(obj) = value.as_object_mut() {
                                        obj.insert("origin".into(), json!([ov.0, ov.1]));
                                    }
                                    let bounds = overlay::bounds(ov.0, ov.1, ov.2.max(1) as u32, ov.3.max(1) as u32);
                                    if let Some(script) = overlay::script_for_in(&value, bounds) {
                                        overlay_window.set_visible(true);
                                        overlay_visible = true;
                                        let _ = overlay_webview.evaluate_script(&script);
                                    }
                                }
                            }
                        }
                    },
                    MainMsg::Tray(ev) => match ev {
                        TrayEvent::Show => {
                            main_window.set_visible(true);
                            main_window.set_minimized(false);
                            main_window.set_focus();
                        }
                        TrayEvent::Quick => {
                            // Quick input never needs the Manager: the small
                            // panel is raised next to the user's screen corner.
                            {
                                let reduction =
                                    interaction.reduce_at(InteractionEvent::Open(Surface::QuickPanel), Instant::now());
                                apply_effects(
                                    &mut interaction,
                                    reduction.effects,
                                    &floating,
                                    &main_window,
                                    &session_tx,
                                    &speaker,
                                );
                                schedule_tick(&interaction);
                            }
                            let q = place_quick_panel(&main_window);
                            if let Some(f) = &floating {
                                f.position_quick(
                                    q.origin.0,
                                    q.origin.1,
                                    q.size.0.max(1) as u32,
                                    q.size.1.max(1) as u32,
                                );
                            }
                        }
                        TrayEvent::Stop => {
                            {
                                let reduction =
                                    interaction.reduce_at(InteractionEvent::Close(Surface::QuickPanel), Instant::now());
                                apply_effects(
                                    &mut interaction,
                                    reduction.effects,
                                    &floating,
                                    &main_window,
                                    &session_tx,
                                    &speaker,
                                );
                                schedule_tick(&interaction);
                            }
                            stop_now(
                                &session_tx,
                                &mic,
                                &mut ptt_active,
                                &mut live_on,
                                &state,
                                &main_webview,
                                &mut last_json,
                                ui_ready,
                            );
                        }
                        TrayEvent::Quit => {
                            quit_now(&session_tx, &mic, &mut brain, &mut tray_icon, &mut hotkey_monitor);
                        }
                    },
                    MainMsg::Hotkey(ev) => match ev {
                        HotkeyEvent::PttDown => {
                            if !ptt_active {
                                if let Some(m) = &mic {
                                    m.start();
                                    ptt_active = true;
                                    ptt_start = Instant::now();
                                    state.ptt = true;
                                    state.ptt_error = None;
                                    let _ = session_tx.send(UiCommand::PttStart);
                                } else {
                                    state.entry("error", "No microphone found: connect one and restart Freefall.");
                                }
                            }
                        }
                        HotkeyEvent::PttUp => {
                            if ptt_active {
                                ptt_active = false;
                                state.ptt = false;
                                if let Some(m) = &mic {
                                    m.stop();
                                }
                                let _ = session_tx.send(UiCommand::AudioEnd);
                            }
                        }
                    },
                    MainMsg::IpcFloating(v) | MainMsg::Ipc(v) if v["cmd"] == "ptt_cancel" => {
                        if ptt_active {
                            ptt_active = false;
                            if let Some(m) = &mic {
                                m.stop();
                            }
                            let _ = session_tx.send(UiCommand::CancelRecording);
                        }
                    }
                    MainMsg::IpcConfirm(v) => match v.get("cmd").and_then(Value::as_str) {
                        Some("confirm_ready") => {
                            confirm_ready = true;
                            push_confirm(&confirm_webview, state.confirm.as_ref(), confirm_ready);
                        }
                        Some("confirm_answer") => {
                            let id = v.get("id").and_then(Value::as_str).unwrap_or("").to_string();
                            let approved = v.get("approved").and_then(Value::as_bool).unwrap_or(false);
                            if state.confirm.as_ref().is_some_and(|c| c.id == id) {
                                let _ = session_tx.send(UiCommand::Confirm {
                                    confirm_id: id,
                                    approved,
                                });
                            }
                        }
                        _ => {}
                    },
                    MainMsg::IpcFloating(v) => match v.get("cmd").and_then(Value::as_str).unwrap_or("") {
                        // The contract's command table (section 10): JS sends an
                        // intent, Rust re-checks it against the current state.
                        "floating_ready" => {
                            if let Some(f) = &floating {
                                let snap = interaction::snapshot_stored(&interaction, &interaction.settings());
                                f.push(&snap);
                            }
                        }
                        "open_quick" => {
                            {
                                let reduction =
                                    interaction.reduce_at(InteractionEvent::Open(Surface::QuickPanel), Instant::now());
                                apply_effects(
                                    &mut interaction,
                                    reduction.effects,
                                    &floating,
                                    &main_window,
                                    &session_tx,
                                    &speaker,
                                );
                                schedule_tick(&interaction);
                            }
                            let q = place_quick_panel(&main_window);
                            if let Some(f) = &floating {
                                f.position_quick(
                                    q.origin.0,
                                    q.origin.1,
                                    q.size.0.max(1) as u32,
                                    q.size.1.max(1) as u32,
                                );
                            }
                        }
                        "hide_quick" | "quick_closed" => {
                            let reduction =
                                interaction.reduce_at(InteractionEvent::Close(Surface::QuickPanel), Instant::now());
                            apply_effects(
                                &mut interaction,
                                reduction.effects,
                                &floating,
                                &main_window,
                                &session_tx,
                                &speaker,
                            );
                            schedule_tick(&interaction);
                        }
                        "open_manager" => {
                            {
                                let reduction =
                                    interaction.reduce_at(InteractionEvent::Close(Surface::QuickPanel), Instant::now());
                                apply_effects(
                                    &mut interaction,
                                    reduction.effects,
                                    &floating,
                                    &main_window,
                                    &session_tx,
                                    &speaker,
                                );
                                schedule_tick(&interaction);
                            }
                            {
                                let reduction =
                                    interaction.reduce_at(InteractionEvent::Open(Surface::Manager), Instant::now());
                                apply_effects(
                                    &mut interaction,
                                    reduction.effects,
                                    &floating,
                                    &main_window,
                                    &session_tx,
                                    &speaker,
                                );
                                schedule_tick(&interaction);
                            }
                        }
                        "submit" => {
                            let text = v.get("text").and_then(Value::as_str).unwrap_or("").trim().to_string();
                            if text.is_empty() || text.chars().count() > 4000 {
                                let notice = Notice::error("That message is empty or too long.", None);
                                {
                                    let reduction =
                                        interaction.reduce_at(InteractionEvent::Notice(notice), Instant::now());
                                    apply_effects(
                                        &mut interaction,
                                        reduction.effects,
                                        &floating,
                                        &main_window,
                                        &session_tx,
                                        &speaker,
                                    );
                                    schedule_tick(&interaction);
                                }
                            } else {
                                if let Some(sp) = &speaker {
                                    sp.stop();
                                }
                                state.entry("user", text.clone());
                                state.steps.clear();
                                state.say.clear();
                                state.current_task = None;
                                let _ = session_tx.send(UiCommand::Submit(text));
                                {
                                    let reduction = interaction
                                        .reduce_at(InteractionEvent::Close(Surface::QuickPanel), Instant::now());
                                    apply_effects(
                                        &mut interaction,
                                        reduction.effects,
                                        &floating,
                                        &main_window,
                                        &session_tx,
                                        &speaker,
                                    );
                                    schedule_tick(&interaction);
                                }
                            }
                        }
                        "ptt_start" => {
                            if !ptt_active && let Some(m) = &mic {
                                m.start();
                                ptt_active = true;
                                ptt_start = Instant::now();
                                state.ptt = true;
                                state.ptt_error = None;
                                let _ = session_tx.send(UiCommand::PttStart);
                                {
                                    let reduction = interaction.reduce_at(InteractionEvent::Ptt(true), Instant::now());
                                    apply_effects(
                                        &mut interaction,
                                        reduction.effects,
                                        &floating,
                                        &main_window,
                                        &session_tx,
                                        &speaker,
                                    );
                                    schedule_tick(&interaction);
                                }
                            }
                        }
                        "ptt_stop" => {
                            if ptt_active {
                                ptt_active = false;
                                state.ptt = false;
                                if let Some(m) = &mic {
                                    m.stop();
                                }
                                let _ = session_tx.send(UiCommand::AudioEnd);
                                {
                                    let reduction = interaction.reduce_at(InteractionEvent::Ptt(false), Instant::now());
                                    apply_effects(
                                        &mut interaction,
                                        reduction.effects,
                                        &floating,
                                        &main_window,
                                        &session_tx,
                                        &speaker,
                                    );
                                    schedule_tick(&interaction);
                                }
                            }
                        }
                        "live" => {
                            let on = v.get("on").and_then(Value::as_bool).unwrap_or(false);
                            if on {
                                if let Some(m) = &mic {
                                    m.start();
                                    live_on = true;
                                    let speak = state.settings.live_speak;
                                    let _ = session_tx.send(UiCommand::Live {
                                        on: true,
                                        provider: None,
                                        speak,
                                    });
                                }
                            } else {
                                live_on = false;
                                if let Some(m) = &mic {
                                    m.stop();
                                }
                                let _ = session_tx.send(UiCommand::Live {
                                    on: false,
                                    provider: None,
                                    speak: false,
                                });
                            }
                            {
                                let reduction = interaction.reduce_at(InteractionEvent::Live(on), Instant::now());
                                apply_effects(
                                    &mut interaction,
                                    reduction.effects,
                                    &floating,
                                    &main_window,
                                    &session_tx,
                                    &speaker,
                                );
                                schedule_tick(&interaction);
                            }
                        }
                        "pause" | "resume" | "cancel" | "revise" => {
                            let verb = v.get("cmd").and_then(Value::as_str).unwrap_or("");
                            let task_id = v.get("task_id").and_then(Value::as_str).unwrap_or("");
                            let revision = v.get("revision").and_then(Value::as_u64).unwrap_or(0);
                            let kind = match verb {
                                "pause" => Some(ControlKind::Pause),
                                "resume" => Some(ControlKind::Resume),
                                "cancel" => Some(ControlKind::Cancel),
                                "revise" => Some(ControlKind::Revise),
                                _ => None,
                            };
                            if let Some(kind) = kind {
                                let instruction = v.get("instruction").and_then(Value::as_str).map(str::to_string);
                                // Re-check capability, task id and revision before
                                // anything reaches the worker (T07).
                                let verdict = if kind == ControlKind::Revise {
                                    interaction::revise_allowed(
                                        &interaction,
                                        task_id,
                                        revision,
                                        instruction.as_deref().unwrap_or(""),
                                    )
                                } else {
                                    interaction::control_allowed(&interaction, task_id, revision, kind)
                                };
                                match verdict {
                                    Ok(effect) => apply_effects(
                                        &mut interaction,
                                        vec![effect],
                                        &floating,
                                        &main_window,
                                        &session_tx,
                                        &speaker,
                                    ),
                                    Err(why) => {
                                        let reduction = interaction.reduce_at(
                                            InteractionEvent::Notice(Notice::error(why, None)),
                                            Instant::now(),
                                        );
                                        apply_effects(
                                            &mut interaction,
                                            reduction.effects,
                                            &floating,
                                            &main_window,
                                            &session_tx,
                                            &speaker,
                                        );
                                        schedule_tick(&interaction);
                                    }
                                }
                            }
                        }
                        "stop" => {
                            if let Some(sp) = &speaker {
                                sp.stop();
                            }
                            stop_now(
                                &session_tx,
                                &mic,
                                &mut ptt_active,
                                &mut live_on,
                                &state,
                                &main_webview,
                                &mut last_json,
                                ui_ready,
                            );
                        }
                        "open_confirmation" => {
                            // Raises the existing confirm card; it never approves.
                            if state.confirm.is_some() {
                                confirm_window.set_visible(true);
                            }
                        }
                        "drag" => {
                            if let Some(f) = &floating {
                                if let Err(e) = f.drag() {
                                    eprintln!("{e}");
                                }
                                // `drag()` returns when the user let go: save the
                                // place the shell ended up in (contract section 5.2).
                                if let Some(rect) = f.outer_rect() {
                                    save_floating_anchor(&main_window, &mut state.settings, rect, &mut last_anchor);
                                }
                            }
                        }
                        _ => {}
                    },
                    MainMsg::IpcOverlay(v) => match v.get("cmd").and_then(Value::as_str) {
                        Some("ready") => {
                            overlay_ready = true;
                            let _ = overlay_webview.evaluate_script(&format!(
                                "window.__overlay && window.__overlay.setOrigin([{},{}]);",
                                ov.0, ov.1
                            ));
                            if overlay_safe && !overlay_queue.is_empty() {
                                overlay_window.set_visible(true);
                                overlay_visible = true;
                                for item in overlay_queue.drain(..) {
                                    let script = format!("window.__overlay && window.__overlay.add({item});");
                                    let _ = overlay_webview.evaluate_script(&script);
                                }
                            }
                        }
                        Some("empty") => {
                            overlay_window.set_visible(false);
                            overlay_visible = false;
                        }
                        _ => {}
                    },
                    MainMsg::Ipc(v) => match v.get("cmd").and_then(Value::as_str).unwrap_or("") {
                        "ready" => {
                            ui_ready = true;
                        }
                        "jserror" => {
                            state.entry(
                                "error",
                                format!(
                                    "UI script error: {}",
                                    v.get("message").and_then(Value::as_str).unwrap_or("")
                                ),
                            );
                        }
                        "submit" => {
                            let text = v.get("text").and_then(Value::as_str).unwrap_or("").trim().to_string();
                            if let Some(sp) = &speaker {
                                sp.stop();
                            }
                            if !text.is_empty() {
                                state.entry("user", text.clone());
                                state.steps.clear();
                                state.say.clear();
                                state.current_task = None;
                                let _ = session_tx.send(UiCommand::Submit(text));
                            }
                        }
                        "stop" => {
                            stop_now(
                                &session_tx,
                                &mic,
                                &mut ptt_active,
                                &mut live_on,
                                &state,
                                &main_webview,
                                &mut last_json,
                                ui_ready,
                            );
                        }
                        "set_mode" => {
                            let mode = v.get("mode").and_then(Value::as_str).unwrap_or("dry-run");
                            if let Some(m) = Mode::parse(mode) {
                                if m == Mode::Drive && !state.settings.drive_consent {
                                    state.entry(
                                        "system",
                                        "Drive mode needs your consent: enable it in the confirmation dialog first.",
                                    );
                                } else if m == Mode::Background && state.settings.private_app.trim().is_empty() {
                                    state.entry("system", "Background mode needs a target app: pick one first.");
                                } else {
                                    state.settings.mode = m.as_str().into();
                                }
                                let _ = state.settings.save();
                                send_configure(
                                    &session_tx,
                                    &state.settings,
                                    brain.as_ref().and_then(|b| b.lock().ok()),
                                );
                            }
                        }
                        "set_private" => {
                            let app = v.get("app").and_then(Value::as_str).unwrap_or("").trim().to_string();
                            state.settings.private_app = app.clone();
                            if app.is_empty() && state.settings.mode == "background" {
                                state.settings.mode = "dry-run".into();
                            }
                            let _ = state.settings.save();
                            send_configure(&session_tx, &state.settings, brain.as_ref().and_then(|b| b.lock().ok()));
                            state.entry(
                                "system",
                                if app.is_empty() {
                                    "Sharing: full screen".into()
                                } else {
                                    format!("Sharing only the windows of {app}")
                                },
                            );
                        }
                        "list_apps" => {
                            state.apps_loaded = false;
                            let _ = session_tx.send(UiCommand::ListApps);
                        }
                        "set_drive_consent" => {
                            let on = v.get("value").and_then(Value::as_bool).unwrap_or(false);
                            state.settings.drive_consent = on;
                            if !on && state.settings.mode == "drive" {
                                state.settings.mode = "dry-run".into();
                            }
                            let _ = state.settings.save();
                            send_configure(&session_tx, &state.settings, brain.as_ref().and_then(|b| b.lock().ok()));
                        }
                        "live" => {
                            let on = v.get("on").and_then(Value::as_bool).unwrap_or(false);
                            if on {
                                if let Some(sp) = &speaker {
                                    sp.stop();
                                }
                                if let Some(m) = &mic {
                                    m.start();
                                    live_on = true;
                                    let speak = state.settings.live_speak;
                                    let _ = session_tx.send(UiCommand::Live {
                                        on: true,
                                        provider: None,
                                        speak,
                                    });
                                } else {
                                    state.entry("error", "No microphone found: connect one and restart Freefall.");
                                }
                            } else {
                                live_on = false;
                                if let Some(m) = &mic {
                                    m.stop();
                                }
                                let _ = session_tx.send(UiCommand::Live {
                                    on: false,
                                    provider: None,
                                    speak: false,
                                });
                            }
                        }
                        "ptt_start" => {
                            if !ptt_active {
                                if let Some(m) = &mic {
                                    m.start();
                                    ptt_active = true;
                                    ptt_start = Instant::now();
                                    state.ptt = true;
                                    state.ptt_error = None;
                                    let _ = session_tx.send(UiCommand::PttStart);
                                } else {
                                    state.entry("error", "No microphone found: connect one and restart Freefall.");
                                }
                            }
                        }
                        "ptt_stop" => {
                            if ptt_active {
                                ptt_active = false;
                                state.ptt = false;
                                if let Some(m) = &mic {
                                    m.stop();
                                }
                                let _ = session_tx.send(UiCommand::AudioEnd);
                            }
                        }
                        "confirm_answer" => {
                            let id = v.get("id").and_then(Value::as_str).unwrap_or("").to_string();
                            let approved = v.get("approved").and_then(Value::as_bool).unwrap_or(false);
                            if state.confirm.as_ref().is_some_and(|c| c.id == id) {
                                let _ = session_tx.send(UiCommand::Confirm {
                                    confirm_id: id,
                                    approved,
                                });
                            }
                        }
                        "consent_accept" => {
                            let recipients = state.consent.take().unwrap_or_default();
                            let _ = session_tx.send(UiCommand::ConsentAccept { recipients });
                        }
                        "consent_decline" => {
                            state.consent = None;
                            let _ = session_tx.send(UiCommand::ConsentDecline);
                        }
                        "settings" | "save_settings" => match apply_settings(&mut state.settings, &v) {
                            Ok(brain_changed) => {
                                // The floating shell follows the saved preferences
                                // at once: no window is restarted for a theme or an
                                // idle-visibility change.
                                show_feedback = state.settings.show_screen_feedback;
                                let prefs = presentation_settings::PresentationSettings::from_json(&settings_for_ui(
                                    &state.settings,
                                ));
                                let reduction = interaction.set_settings(prefs);
                                apply_effects(
                                    &mut interaction,
                                    reduction.effects,
                                    &floating,
                                    &main_window,
                                    &session_tx,
                                    &speaker,
                                );
                                if let Err(e) = set_launch_at_login(state.settings.launch_at_login) {
                                    state.entry("error", e);
                                }
                                main_window.set_always_on_top(state.settings.always_on_top);
                                let _ = state.settings.save();
                                if let Ok(hk) = Hotkey::parse(&state.settings.hotkey) {
                                    state.hotkey_label = hk.label();
                                    hotkey_monitor.take();
                                    hotkey_monitor = start_hotkey(&state.settings.hotkey, proxy.clone());
                                }
                                if brain_changed {
                                    brain.take();
                                    state.brain_state = "starting".into();
                                    state.brain_error = None;
                                    state.brain_notes.clear();
                                    state.session_detail = "Starting the brain…".into();
                                    start_brain_async(state.settings.clone(), proxy.clone());
                                } else {
                                    send_configure(
                                        &session_tx,
                                        &state.settings,
                                        brain.as_ref().and_then(|b| b.lock().ok()),
                                    );
                                }
                                state.entry("system", "Settings saved.");
                            }
                            Err(e) => state.entry("error", e),
                        },
                        "clear_key" => {
                            let env = v.get("env").and_then(Value::as_str).unwrap_or("");
                            if KEY_ACCOUNTS.contains(&env) {
                                let _ = delete_key(env);
                                state.entry("system", format!("Removed the saved {env}."));
                                brain.take();
                                state.brain_state = "starting".into();
                                state.brain_error = None;
                                state.session_detail = "Starting the brain…".into();
                                start_brain_async(state.settings.clone(), proxy.clone());
                            }
                        }
                        "drag" => {
                            let _ = main_window.drag_window();
                        }
                        "minimize" => {
                            main_window.set_minimized(true);
                        }
                        "hide" => {
                            main_window.set_visible(false);
                        }
                        "quit" => {
                            if let Some(sp) = &speaker {
                                sp.stop();
                            }
                            quit_now(&session_tx, &mic, &mut brain, &mut tray_icon, &mut hotkey_monitor);
                        }
                        _ => {}
                    },
                }
                push_main(&main_webview, &state, &mut last_json, ui_ready);
            }
            _ => {}
        }
    });
}

fn send_configure<'a>(
    tx: &Sender<UiCommand>,
    settings: &Settings,
    brain: Option<std::sync::MutexGuard<'a, BrainHandle>>,
) {
    if let Some(b) = brain {
        let cfg = configure_for(settings, &b);
        let _ = tx.send(UiCommand::Configure(cfg));
    }
}

fn start_hotkey(spec: &str, proxy: EventLoopProxy<MainMsg>) -> Option<HotkeyMonitor> {
    let hotkey = Hotkey::parse(spec).ok()?;
    match HotkeyMonitor::start(hotkey, move |ev| {
        let _ = proxy.send_event(MainMsg::Hotkey(ev));
    }) {
        Ok(m) => Some(m),
        Err(e) => {
            eprintln!("hotkey: {e}");
            None
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn stop_now(
    session_tx: &Sender<UiCommand>,
    mic: &Option<Mic>,
    ptt_active: &mut bool,
    live_on: &mut bool,
    state: &UiState,
    webview: &WebView,
    last_json: &mut String,
    ready: bool,
) {
    *ptt_active = false;
    *live_on = false;
    if let Some(m) = mic {
        m.stop();
    }
    let _ = session_tx.send(UiCommand::Stop);
    push_main(webview, state, last_json, ready);
}

fn quit_now(
    session_tx: &Sender<UiCommand>,
    mic: &Option<Mic>,
    brain: &mut Option<std::sync::Arc<std::sync::Mutex<BrainHandle>>>,
    tray_icon: &mut Option<Tray>,
    hotkey_monitor: &mut Option<HotkeyMonitor>,
) -> ! {
    if let Some(m) = mic {
        m.stop();
    }
    if let Some(sched) = TICK_SCHEDULER.get() {
        sched.cancel();
    }
    // Stop speech first, then any task, then the worker itself; the worker's
    // shutdown releases held keys and stops the player/audio.
    let _ = session_tx.send(UiCommand::StopSpeaking);
    let _ = session_tx.send(UiCommand::Stop);
    let _ = session_tx.send(UiCommand::Shutdown);
    // Dropping these stops the brain child, removes the tray icon and unhooks
    // the shortcut; the session worker releases any held keys on shutdown.
    brain.take();
    tray_icon.take();
    hotkey_monitor.take();
    std::thread::sleep(Duration::from_millis(180));
    std::process::exit(0);
}

/// Apply the settings dialog's fields. Returns whether the brain needs a
/// restart (provider, model, voice settings or a newly stored key changed).
fn apply_settings(settings: &mut Settings, v: &Value) -> Result<bool, String> {
    let before = (
        settings.provider.clone(),
        settings.model.clone(),
        settings.stt.clone(),
        settings.stt_language.clone(),
    );
    let mut key_changed = false;

    if let Some(provider) = v.get("provider").and_then(Value::as_str) {
        let Some(def) = PROVIDERS.iter().find(|p| p.id == provider) else {
            return Err(format!("unknown provider {provider:?}"));
        };
        if settings.provider != def.id {
            settings.provider = def.id.to_string();
            if v.get("model").and_then(Value::as_str).is_none() {
                settings.model = def.default_model.to_string();
            }
        }
    }
    if let Some(model) = v.get("model").and_then(Value::as_str) {
        let m = model.trim();
        settings.model = if m.is_empty() {
            settings.provider_def().default_model.to_string()
        } else {
            m.to_string()
        };
    }
    if let Some(stt) = v.get("stt").and_then(Value::as_str) {
        settings.stt = match stt.trim() {
            "" | "off" => "off".into(),
            "openai" => "openai:gpt-4o-mini-transcribe".into(),
            "deepgram" => "deepgram:nova-3".into(),
            "fake" => "fake:hello from the microphone".into(),
            other => other.to_string(),
        };
    }
    if let Some(lang) = v.get("stt_language").and_then(Value::as_str) {
        settings.stt_language = lang.trim().to_ascii_lowercase();
    }
    if let Some(key) = v.get("api_key").and_then(Value::as_str) {
        let key = key.trim();
        if !key.is_empty()
            && let Some(env) = settings.provider_def().key_env
        {
            store_key(env, key)?;
            key_changed = true;
        }
    }
    if let Some(key) = v.get("openai_key").and_then(Value::as_str) {
        let key = key.trim();
        if !key.is_empty() {
            store_key("OPENAI_API_KEY", key)?;
            key_changed = true;
        }
    }
    if let Some(key) = v.get("deepgram_key").and_then(Value::as_str) {
        let key = key.trim();
        if !key.is_empty() {
            store_key("DEEPGRAM_API_KEY", key)?;
            key_changed = true;
        }
    }
    if let Some(b) = v.get("always_on_top").and_then(Value::as_bool) {
        settings.always_on_top = b;
    }
    // V1.2 presentation preferences (contract section 8): accepted as read,
    // stored with the rest. A value the build does not know keeps the default.
    if let Some(b) = v.get("start_in_background").and_then(Value::as_bool) {
        settings.start_in_background = b;
    }
    if let Some(b) = v.get("show_screen_feedback").and_then(Value::as_bool) {
        settings.show_screen_feedback = b;
    }
    if let Some(b) = v.get("auto_hide_result").and_then(Value::as_bool) {
        settings.auto_hide_result = b;
    }
    if let Some(b) = v.get("reduced_motion").and_then(Value::as_bool) {
        settings.reduced_motion = b;
    }
    if let Some(idle) = v.get("idle_visibility").and_then(Value::as_str)
        && matches!(idle, "hidden" | "icon")
    {
        settings.idle_visibility = idle.to_string();
    }
    if let Some(theme) = v.get("theme").and_then(Value::as_str)
        && matches!(theme, "system" | "light" | "dark")
    {
        settings.theme = theme.to_string();
    }
    if let Some(b) = v.get("launch_at_login").and_then(Value::as_bool) {
        settings.launch_at_login = b;
    }
    if let Some(b) = v.get("draw").and_then(Value::as_bool) {
        settings.draw = b;
    }
    if let Some(b) = v.get("voice_replies").and_then(Value::as_bool) {
        settings.voice_replies = b;
    }
    if let Some(b) = v.get("live_speak").and_then(Value::as_bool) {
        settings.live_speak = b;
    }
    if let Some(b) = v.get("drive_consent").and_then(Value::as_bool) {
        settings.drive_consent = b;
        if !b && settings.mode == "drive" {
            settings.mode = "dry-run".into();
        }
    }
    if let Some(hk) = v.get("hotkey").and_then(Value::as_str) {
        let spec = hk.trim().to_ascii_lowercase();
        Hotkey::parse(&spec)?;
        settings.hotkey = spec;
    }
    if settings.provider_def().scripted && !matches!(settings.mode.as_str(), "dry-run" | "guide") {
        settings.mode = "dry-run".into();
    }
    if v.get("finish_onboarding").and_then(Value::as_bool) == Some(true) {
        settings.onboarded = true;
    }
    if v.get("reset_onboarding").and_then(Value::as_bool) == Some(true) {
        settings.onboarded = false;
    }
    let after = (
        settings.provider.clone(),
        settings.model.clone(),
        settings.stt.clone(),
        settings.stt_language.clone(),
    );
    Ok(key_changed || before != after)
}
