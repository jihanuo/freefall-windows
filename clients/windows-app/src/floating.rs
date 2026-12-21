//! The floating shell: one frameless, transparent, always-on-top window with
//! three views (icon, capsule, quick panel), plus a lazily created second
//! window for the quick panel because a window created with
//! `with_focusable(false)` cannot receive typing.
//!
//! ## Wiring (done by the integration lead in `main.rs`)
//!
//! ```ignore
//! mod interaction;
//! mod floating;
//!
//! // in `MainMsg`:
//! //     IpcFloating(serde_json::Value),
//! ```
//!
//! The IPC handlers in this module forward every message from either floating
//! window to the lead as `MainMsg::IpcFloating(Value)`; the JSON is exactly
//! what `ui/floating.js` sent (contract section 10). The lead routes it to
//! `interaction::reduce` / the session channel. `floating.rs` itself never
//! sends a `UiCommand`, opens the confirm card, or approves anything.
//!
//! Window events: the lead should give this module first refusal in its
//! `Event::WindowEvent` arm:
//!
//! ```ignore
//! if floating.handle_window_event(window_id, &event) { /* handled */ }
//! ```
//!
//! A close request on either window hides it instead of destroying it (a
//! destroyed window cannot be shown again), and a quick panel that loses
//! focus hides itself and reports `{"cmd":"quick_closed"}` as
//! `MainMsg::IpcFloating`, so JS and Rust agree about the panel being open.
//!
//! Capture: both windows are excluded from screen captures with
//! `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` on the HWND tao owns
//! (never a `FindWindowW` by title). `FREEFALL_FLOATING_CAPTURABLE=1` skips
//! this for debugging, mirroring the overlay's escape hatch.
//!
//! The HTML is `ui/floating.html` with the marked `<style>` and `<script>`
//! blocks replaced by `ui/floating.css` and `ui/floating.js`, so a release
//! build carries everything and never reads the source directory.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Mutex, MutexGuard};

use serde_json::{Value, json};
use tao::dpi::{LogicalSize, PhysicalPosition, PhysicalSize};
use tao::event::WindowEvent;
use tao::event_loop::{EventLoop, EventLoopProxy, EventLoopWindowTarget};
// `with_skip_taskbar`, `with_focusable` is generic; the Windows-only builder
// extension supplies the skip-taskbar flag.
use tao::platform::windows::WindowBuilderExtWindows;
use tao::window::{Icon, Window, WindowBuilder, WindowId};
use wry::{WebView, WebViewBuilder};

use crate::MainMsg;
// The pure rectangle geometry lives in placement.rs; the shell only reports
// where it is.
use crate::placement as placement_rect;
use crate::interaction::Surface;

const FLOATING_HTML: &str = include_str!("../ui/floating.html");
const FLOATING_CSS: &str = include_str!("../ui/floating.css");
const FLOATING_JS: &str = include_str!("../ui/floating.js");

/// Delimiters in `ui/floating.html`. Only the text between the matching pair
/// is replaced; the markers stay so the substitution is obvious in the built
/// document.
const STYLE_BEGIN: &str = "<!-- FF_STYLE_BEGIN -->";
const STYLE_END: &str = "<!-- FF_STYLE_END -->";
const SCRIPT_BEGIN: &str = "<!-- FF_SCRIPT_BEGIN -->";
const SCRIPT_END: &str = "<!-- FF_SCRIPT_END -->";

/// Unique window titles. They are not used for HWND lookup any more, but a
/// title is still needed for the task switcher and for debugging tools.
pub const TITLE_PRIMARY: &str = "Freefall Floating";
pub const TITLE_QUICK: &str = "Freefall Floating Quick";

pub const VIEW_ICON: &str = "icon";
pub const VIEW_CAPSULE: &str = "capsule";
pub const VIEW_QUICK: &str = "quick";

/// Shell sizes in DIP (contract section 10).
pub const ICON_DIP: (u32, u32) = (44, 44);
pub const CAPSULE_DIP: (u32, u32) = (320, 52);
pub const QUICK_DIP: (u32, u32) = (480, 280);

/// The initialisation script that tells `floating.js` this document is the
/// focusable quick panel. Its view never follows the snapshot's `surface`.
const QUICK_INIT_SCRIPT: &str = "window.__floating_initial = 'quick';";

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    // A panic in a window callback must not make the shell unusable.
    m.lock().unwrap_or_else(|e| e.into_inner())
}

/// The DIP size of one view. Pure, unit tested.
fn dip_for(view: &str) -> (u32, u32) {
    match view {
        VIEW_ICON => ICON_DIP,
        VIEW_CAPSULE => CAPSULE_DIP,
        VIEW_QUICK => QUICK_DIP,
        _ => CAPSULE_DIP,
    }
}

/// Whether a contract-section-4 snapshot shows an active microphone or screen
/// capture (including Live listening). Pure, unit tested.
fn capture_active_in(snapshot_json: &str) -> bool {
    let Ok(v) = serde_json::from_str::<Value>(snapshot_json) else {
        return false;
    };
    let mic = v.get("mic").and_then(Value::as_str).unwrap_or("");
    let screen = v
        .get("screen")
        .and_then(|s| s.get("state"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let live = v.get("live_enabled").and_then(Value::as_bool).unwrap_or(false);
    live || matches!(mic, "listening" | "starting") || screen == "streaming"
}

/// Surface policy guard: an idle-hidden (or disabled-icon) surface must never
/// hide an active capture/listening state. Pure, unit tested.
fn effective_surface(requested: Surface, icon_allowed: bool, capture_active: bool) -> Surface {
    if capture_active && matches!(requested, Surface::Hidden | Surface::Icon) {
        return Surface::Capsule;
    }
    if matches!(requested, Surface::Icon) && !icon_allowed {
        return Surface::Hidden;
    }
    requested
}

fn window_raw_hwnd(window: &Window) -> isize {
    #[cfg(windows)]
    {
        use tao::platform::windows::WindowExtWindows;
        window.hwnd()
    }
    #[cfg(not(windows))]
    {
        let _ = window;
        0
    }
}

/// Replace the text between `begin` and `end` with a fresh `<style>`/`<script>`
/// block holding `body`. The markers themselves are kept.
///
/// This deliberately does not do a bare `str::replace` of arbitrary content:
/// a snapshot string or a CSS comment containing a marker must not be able to
/// rewrite the document. Only the first marked span is replaced, and a missing
/// marker is an error rather than a silently unstyled window.
fn splice(html: &str, begin: &str, end: &str, open: &str, close: &str, body: &str) -> Result<String, String> {
    let at = html
        .find(begin)
        .ok_or_else(|| format!("floating.html: missing marker {begin:?}"))?;
    let after_begin = at + begin.len();
    let rest = &html[after_begin..];
    let end_rel = rest
        .find(end)
        .ok_or_else(|| format!("floating.html: missing marker {end:?}"))?;
    let after_end = after_begin + end_rel;

    let mut out = String::with_capacity(html.len() + body.len() + open.len() + close.len() + 4);
    out.push_str(&html[..after_begin]);
    out.push('\n');
    out.push_str(open);
    out.push('\n');
    out.push_str(body);
    if !body.ends_with('\n') {
        out.push('\n');
    }
    out.push_str(close);
    out.push('\n');
    out.push_str(&html[after_end..]);
    Ok(out)
}

/// The single self-contained document handed to both windows.
///
/// An asset that contains its own closing tag would end the block early, so
/// that is rejected instead of producing a corrupted document.
pub fn composed_html() -> Result<String, String> {
    let css = FLOATING_CSS;
    let js = FLOATING_JS;
    if css.to_ascii_lowercase().contains("</style") {
        return Err("floating.css contains a closing style tag".into());
    }
    if js.to_ascii_lowercase().contains("</script") {
        return Err("floating.js contains a closing script tag".into());
    }
    let step = splice(FLOATING_HTML, STYLE_BEGIN, STYLE_END, "<style>", "</style>", css)?;
    splice(&step, SCRIPT_BEGIN, SCRIPT_END, "<script>", "</script>", js)
}

/// One guarded script evaluation: a window that is gone, a navigation in
/// progress or a scripting error is logged and never panics the UI thread.
pub fn execute_script(webview: &WebView, js: &str) {
    if let Err(e) = webview.evaluate_script(js) {
        eprintln!("floating: script: {e}");
    }
}

/// Keep a window out of screen captures. Uses the HWND tao owns, not a
/// `FindWindowW` by title, so the right window is affected even when the title
/// is not unique (and there is no window-class race).
///
/// `SetWindowDisplayAffinity` is verified with `GetWindowDisplayAffinity`:
/// a window whose exclusion did not actually take effect is reported as an
/// error and the shell never shows it (fail closed, never leak into capture).
#[cfg(windows)]
fn exclude_from_capture(window: &Window) -> Result<(), String> {
    use tao::platform::windows::WindowExtWindows;
    use windows::Win32::Foundation::HWND;
    use windows::Win32::UI::WindowsAndMessaging::{
        GetWindowDisplayAffinity, SetWindowDisplayAffinity, WDA_EXCLUDEFROMCAPTURE,
    };

    let raw = window.hwnd();
    if raw == 0 {
        return Err("floating: window has no HWND yet".into());
    }
    let hwnd = HWND(raw as *mut core::ffi::c_void);
    // SAFETY: `raw` is the HWND tao created for this window on this thread and
    // the window is alive for as long as `window` is.
    unsafe { SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE) }
        .map_err(|e| format!("floating: SetWindowDisplayAffinity: {e}"))?;
    let mut affinity = 0u32;
    // SAFETY: valid out-parameter.
    unsafe { GetWindowDisplayAffinity(hwnd, &mut affinity) }
        .map_err(|e| format!("floating: GetWindowDisplayAffinity: {e}"))?;
    if affinity != WDA_EXCLUDEFROMCAPTURE.0 {
        return Err(format!(
            "floating: capture exclusion not active (affinity {affinity})"
        ));
    }
    Ok(())
}

#[cfg(not(windows))]
fn exclude_from_capture(_window: &Window) -> Result<(), String> {
    Err("floating: capture exclusion is Windows-only".into())
}

fn capture_escape_hatch() -> bool {
    std::env::var_os("FREEFALL_FLOATING_CAPTURABLE").is_some()
}

#[cfg(windows)]
fn current_foreground() -> Option<isize> {
    use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;
    // SAFETY: no arguments, returns a handle or null.
    let hwnd = unsafe { GetForegroundWindow() };
    if hwnd.0.is_null() {
        None
    } else {
        Some(hwnd.0 as isize)
    }
}

#[cfg(not(windows))]
fn current_foreground() -> Option<isize> {
    None
}

/// Return focus to `target` (the window that was foreground before the user
/// opened the quick panel) when it is still alive. Best-effort: Windows may
/// refuse a foreground change without user input, which is harmless.
#[cfg(windows)]
fn restore_foreground(target: isize) {
    use windows::Win32::Foundation::HWND;
    use windows::Win32::UI::WindowsAndMessaging::{IsWindow, SetForegroundWindow};
    if target == 0 {
        return;
    }
    let hwnd = HWND(target as *mut core::ffi::c_void);
    // SAFETY: IsWindow validates the handle before we pass it to
    // SetForegroundWindow.
    unsafe {
        if IsWindow(Some(hwnd)).as_bool() {
            let _ = SetForegroundWindow(hwnd);
        }
    }
}

#[cfg(not(windows))]
fn restore_foreground(_target: isize) {}

/// The lazily created, focusable quick panel.
struct Quick {
    window: Window,
    webview: WebView,
    ready: std::sync::Arc<AtomicBool>,
    visible: AtomicBool,
    /// Foreground HWND before the user opened the panel; restored when the
    /// panel closes and still owns focus.
    previous_foreground: Mutex<Option<isize>>,
    /// Last snapshot JSON sent to this webview (its own change detector).
    last: Mutex<String>,
}

/// The floating windows of this app.
pub struct Floating {
    window: Window,
    webview: Option<WebView>,
    quick: Mutex<Option<Quick>>,
    /// Set by the IPC handler when the primary document posts
    /// `{"cmd":"floating_ready"}`. Nothing is evaluated before that: WebView2
    /// refuses scripts during navigation.
    ready: std::sync::Arc<AtomicBool>,
    /// Last JSON actually sent to the primary webview; a repeated snapshot is
    /// skipped. Only updated when a push really happened, so a snapshot
    /// pushed before `floating_ready` is not mistaken for one that arrived.
    last: Mutex<String>,
    /// Physical inner size of the primary window, for de-duplicating resizes.
    last_size: AtomicU64,
    /// Whether `position()` should target the quick panel.
    active_quick: AtomicBool,
    /// Whether windows from this shell are excluded from screen capture (or
    /// the explicit debug escape hatch is on). False means every show fails
    /// closed instead of putting a capturable window on screen.
    capture_safe: AtomicBool,
    /// Current primary view (icon/capsule/quick), for DPI-change resizes.
    current_view: Mutex<String>,
    /// The newest snapshot handed to `push`, even before the document is
    /// ready. Used to keep capture/listening visible regardless of surface.
    latest: Mutex<String>,
    last_error: Mutex<Option<String>>,
    proxy: EventLoopProxy<MainMsg>,
    /// Target used to create the quick window later, inside the event loop.
    /// Cloning the target is cheap (it is an `Arc` inside tao).
    target: EventLoopWindowTarget<MainMsg>,
    icon: Option<Icon>,
    html: String,
}

impl Floating {
    /// Create the primary (icon/capsule) window and its webview. The window is
    /// hidden until `set_surface` says otherwise.
    ///
    /// `event_loop` is the loop `main` already built for `MainMsg`; the module
    /// keeps a clone of its window target so the quick panel can be created on
    /// first use from inside the loop callback.
    pub fn build(
        event_loop: &EventLoop<MainMsg>,
        icon: Option<Icon>,
        proxy: EventLoopProxy<MainMsg>,
    ) -> Result<Floating, String> {
        let html = composed_html()?;
        let target: EventLoopWindowTarget<MainMsg> = EventLoopWindowTarget::clone(
            <EventLoop<MainMsg> as std::ops::Deref>::deref(event_loop),
        );

        let window = WindowBuilder::new()
            .with_title(TITLE_PRIMARY)
            .with_inner_size(LogicalSize::new(ICON_DIP.0 as f64, ICON_DIP.1 as f64))
            .with_resizable(false)
            .with_decorations(false)
            .with_transparent(true)
            .with_visible(false)
            .with_always_on_top(true)
            .with_skip_taskbar(true)
            // Icon and capsule never take focus; the quick panel is a separate
            // window precisely because of this flag. `with_focused(false)`
            // makes tao show the window with SW_SHOWNOACTIVATE as well.
            .with_focusable(false)
            .with_focused(false)
            .with_window_icon(icon.clone())
            .build(&target)
            .map_err(|e| format!("floating: primary window: {e}"))?;

        // Shared with the IPC handler, which runs on this (UI) thread: by the
        // time the lead's event loop sees `IpcFloating(floating_ready)`,
        // `is_ready()` is already true and a push is not dropped.
        let ready = std::sync::Arc::new(AtomicBool::new(false));
        let webview = WebViewBuilder::new()
            .with_html(html.as_str())
            .with_transparent(true)
            .with_devtools(cfg!(debug_assertions))
            .with_ipc_handler({
                let p = proxy.clone();
                let shared = std::sync::Arc::clone(&ready);
                move |req| {
                    let parsed = serde_json::from_str::<Value>(req.body()).ok();
                    if let Some(v) = parsed.as_ref()
                        && v.get("cmd").and_then(Value::as_str) == Some("floating_ready")
                    {
                        shared.store(true, Ordering::SeqCst);
                    }
                    if let Some(v) = parsed {
                        let _ = p.send_event(MainMsg::IpcFloating(v));
                    }
                }
            })
            .build(&window)
            .map_err(|e| format!("floating: primary webview: {e}"))?;

        let capture_safe = if capture_escape_hatch() {
            true
        } else {
            match exclude_from_capture(&window) {
                Ok(()) => true,
                Err(e) => {
                    eprintln!("{e}");
                    false
                }
            }
        };

        Ok(Floating {
            window,
            webview: Some(webview),
            quick: Mutex::new(None),
            ready,
            last: Mutex::new(String::new()),
            last_size: AtomicU64::new(u64::MAX),
            active_quick: AtomicBool::new(false),
            capture_safe: AtomicBool::new(capture_safe),
            current_view: Mutex::new(VIEW_ICON.to_string()),
            latest: Mutex::new(String::new()),
            last_error: Mutex::new(None),
            proxy,
            target,
            icon,
            html,
        })
    }

    /// Show the surface the interaction state chose. `icon_allowed` is the
    /// idle visibility setting: an Icon surface with `icon_allowed == false`
    /// becomes hidden instead of showing an icon the user turned off.
    ///
    /// Sizes are in DIP; placement is UI-C's (`position` / `position_quick`),
    /// which is why nothing here reads the settings or monitors.
    pub fn set_surface(&self, surface: Surface, icon_allowed: bool) -> Result<(), String> {
        // Idle-hidden (or icon-hidden) must never hide an active listening or
        // screen-capture state: force the capsule so the user can see it.
        let capture = capture_active_in(&lock(&self.latest));
        let surface = effective_surface(surface, icon_allowed, capture);
        let result = match surface {
            Surface::Hidden | Surface::Manager => {
                self.window.set_visible(false);
                self.hide_quick();
                Ok(())
            }
            Surface::Icon if !icon_allowed => {
                self.window.set_visible(false);
                self.hide_quick();
                Ok(())
            }
            Surface::Icon => self.show_primary(VIEW_ICON),
            Surface::Capsule => self.show_primary(VIEW_CAPSULE),
            Surface::QuickPanel => self.show_quick(),
        };
        if let Err(e) = &result {
            self.set_error(e);
        }
        result
    }

    /// Push a contract-section-4 snapshot. A snapshot identical to the last
    /// one actually sent is skipped, so a 15 Hz mic level does not re-render
    /// text it did not change. Before the document is ready nothing is sent;
    /// the lead pushes again on `floating_ready` (see `is_ready`).
    pub fn push(&self, snapshot: &Value) {
        let json = snapshot.to_string();
        *lock(&self.latest) = json.clone();
        if !self.is_ready() {
            return;
        }
        {
            let mut last = lock(&self.last);
            if *last == json {
                return;
            }
            *last = json.clone();
        }
        self.evaluate_primary(&format!(
            "window.__floating && window.__floating.state({json});"
        ));

        // The quick panel shows the same snapshot, with its own change check.
        // The guard is bound first: the panel's webview is borrowed from it.
        let guard = lock(&self.quick);
        if let Some(quick) = guard.as_ref() {
            let mut qlast = lock(&quick.last);
            if *qlast != json {
                *qlast = json.clone();
                execute_script(
                    &quick.webview,
                    &format!("window.__floating && window.__floating.state({json});"),
                );
            }
        }
    }

    /// Whether the primary document has posted `floating_ready` and accepts
    /// scripts and snapshots.
    pub fn is_ready(&self) -> bool {
        self.ready.load(Ordering::SeqCst)
    }

    /// Run `js` in the active floating document (the quick panel while it is
    /// the current surface, otherwise the primary window). Guarded: no-op
    /// before ready, errors are logged.
    pub fn evaluate(&self, js: &str) {
        if self.active_quick.load(Ordering::SeqCst) {
            self.evaluate_quick(js);
        } else {
            self.evaluate_primary(js);
        }
    }

    /// Where the primary window is now, in physical pixels: the caller saves
    /// it as the anchor after a drag. `None` while the window does not exist.
    pub fn outer_rect(&self) -> Option<placement_rect::Rect> {
        let pos = self.window.outer_position().ok()?;
        let size = self.window.outer_size();
        Some(placement_rect::Rect::new(pos.x, pos.y, size.width as i32, size.height as i32))
    }

    /// Start an OS window drag on the primary window (contract `drag`).
    pub fn drag(&self) -> Result<(), String> {
        self.window.drag_window().map_err(|e| {
            let msg = format!("floating: drag: {e}");
            self.set_error(&msg);
            msg
        })
    }

    /// Move and resize the current floating window. Coordinates are physical
    /// pixels, matching `placement.rs`; UI-C owns them.
    pub fn position(&self, x: i32, y: i32, w: u32, h: u32) {
        if self.active_quick.load(Ordering::SeqCst) {
            self.position_quick(x, y, w, h);
        } else {
            self.position_primary(x, y, w, h);
        }
    }

    /// Move and resize the primary (icon/capsule) window explicitly, even if
    /// a stale `active_quick` flag is set. Physical pixels.
    pub fn position_primary(&self, x: i32, y: i32, w: u32, h: u32) {
        self.window.set_outer_position(PhysicalPosition::new(x, y));
        if w > 0 && h > 0 {
            self.last_size
                .store(((w as u64) << 32) | h as u64, Ordering::SeqCst);
            self.window.set_inner_size(PhysicalSize::new(w, h));
        }
    }

    /// Move and resize the quick panel (physical pixels). A no-op while the
    /// panel has not been created.
    pub fn position_quick(&self, x: i32, y: i32, w: u32, h: u32) {
        let guard = lock(&self.quick);
        if let Some(quick) = guard.as_ref() {
            quick.window.set_outer_position(PhysicalPosition::new(x, y));
            if w > 0 && h > 0 {
                quick.window.set_inner_size(PhysicalSize::new(w, h));
            }
        }
    }

    /// Hide the quick panel without closing it, resetting the JS input and
    /// returning focus to the window that had it before the user opened the
    /// panel. Restoring only happens while the panel still owns focus, so a
    /// focus loss to another app never steals focus back.
    pub fn hide_quick(&self) {
        self.active_quick.store(false, Ordering::SeqCst);
        // The guard is released before the script runs: `evaluate_quick`
        // takes the same lock, and `std::sync::Mutex` is not re-entrant.
        let (hidden, had_focus, previous) = {
            let mut guard = lock(&self.quick);
            match guard.as_mut() {
                Some(quick) => {
                    let hwnd = window_raw_hwnd(&quick.window);
                    let had_focus = hwnd != 0 && current_foreground() == Some(hwnd);
                    let previous = lock(&quick.previous_foreground).take();
                    let was_visible = quick.visible.swap(false, Ordering::SeqCst);
                    if was_visible {
                        quick.window.set_visible(false);
                    }
                    (was_visible, had_focus, previous)
                }
                None => (false, false, None),
            }
        };
        if hidden {
            if had_focus
                && let Some(prev) = previous
                && prev != window_raw_hwnd(&self.window)
            {
                restore_foreground(prev);
            }
            self.evaluate_quick("window.__floating && window.__floating.quick_closed();");
        }
    }

    /// Give this module first refusal on a window event. Returns true when the
    /// event was consumed (close requests become hide; a quick panel that lost
    /// focus hides and reports `quick_closed`; a DPI change resizes the shell
    /// to the same DIP size on the new scale).
    pub fn handle_window_event(&self, window_id: WindowId, event: &WindowEvent) -> bool {
        if window_id == self.window.id() {
            match event {
                WindowEvent::CloseRequested => {
                    self.window.set_visible(false);
                    true
                }
                WindowEvent::ScaleFactorChanged {
                    scale_factor, ..
                } => {
                    let view = lock(&self.current_view).clone();
                    let dip = dip_for(&view);
                    self.resize_primary_at(dip, *scale_factor);
                    true
                }
                _ => false,
            }
        } else {
            self.handle_quick_event(window_id, event)
        }
    }

    fn handle_quick_event(&self, window_id: WindowId, event: &WindowEvent) -> bool {
        let is_quick = lock(&self.quick)
            .as_ref()
            .is_some_and(|q| q.window.id() == window_id);
        if !is_quick {
            return false;
        }

        match event {
            WindowEvent::CloseRequested => {
                self.hide_quick();
                self.notify_quick_closed();
                true
            }
            WindowEvent::Focused(false) => {
                let visible = lock(&self.quick)
                    .as_ref()
                    .is_some_and(|q| q.visible.load(Ordering::SeqCst));
                if !visible {
                    return false;
                }
                self.hide_quick();
                self.notify_quick_closed();
                true
            }
            WindowEvent::ScaleFactorChanged {
                scale_factor, ..
            } => {
                let scale = if scale_factor.is_finite() && *scale_factor > 0.0 {
                    *scale_factor
                } else {
                    1.0
                };
                let w = (QUICK_DIP.0 as f64 * scale).round().max(1.0) as u32;
                let h = (QUICK_DIP.1 as f64 * scale).round().max(1.0) as u32;
                if let Some(quick) = lock(&self.quick).as_ref() {
                    quick.window.set_inner_size(PhysicalSize::new(w, h));
                }
                true
            }
            _ => false,
        }
    }

    pub fn primary_window_id(&self) -> WindowId {
        self.window.id()
    }

    pub fn quick_window_id(&self) -> Option<WindowId> {
        lock(&self.quick).as_ref().map(|q| q.window.id())
    }

    /// The last error a `&self` method hit (window creation, capture affinity).
    /// `set_surface(QuickPanel)` is the one that can fail at runtime.
    pub fn last_error(&self) -> Option<String> {
        lock(&self.last_error).clone()
    }

    /* ------------------------------------------------------------ internal */

    fn show_primary(&self, view: &str) -> Result<(), String> {
        self.require_capture_safe()?;
        self.resize_primary(dip_for(view));
        self.active_quick.store(false, Ordering::SeqCst);
        *lock(&self.current_view) = view.to_string();
        self.window.set_visible(true);
        // `mode` only switches the view; the next snapshot may switch it again
        // from its computed `surface`.
        self.evaluate_primary(&format!(
            "window.__floating && window.__floating.mode('{view}');"
        ));
        Ok(())
    }

    fn require_capture_safe(&self) -> Result<(), String> {
        if self.capture_safe.load(Ordering::SeqCst) {
            Ok(())
        } else {
            Err("floating: capture exclusion is unavailable; the shell stays hidden".into())
        }
    }

    fn resize_primary(&self, dip: (u32, u32)) {
        self.resize_primary_at(dip, self.window.scale_factor());
    }

    fn resize_primary_at(&self, dip: (u32, u32), scale: f64) {
        let scale = if scale.is_finite() && scale > 0.0 { scale } else { 1.0 };
        let pw = (dip.0 as f64 * scale).round().max(1.0) as u32;
        let ph = (dip.1 as f64 * scale).round().max(1.0) as u32;
        let key = ((pw as u64) << 32) | ph as u64;
        if self.last_size.swap(key, Ordering::SeqCst) != key {
            self.window.set_inner_size(PhysicalSize::new(pw, ph));
        }
    }

    fn show_quick(&self) -> Result<(), String> {
        self.require_capture_safe()?;
        self.ensure_quick()?;
        let g = lock(&self.quick);
        if let Some(quick) = g.as_ref() {
            self.active_quick.store(true, Ordering::SeqCst);
            let was_visible = quick.visible.swap(true, Ordering::SeqCst);
            if !was_visible {
                // Remember who had focus before the user opened the panel so
                // closing it can put focus back (not steal it from a new app).
                let quick_hwnd = window_raw_hwnd(&quick.window);
                let primary_hwnd = window_raw_hwnd(&self.window);
                if let Some(fg) = current_foreground()
                    && fg != quick_hwnd
                    && fg != primary_hwnd
                {
                    *lock(&quick.previous_foreground) = Some(fg);
                }
            }
            quick.window.set_visible(true);
            if !was_visible {
                quick.window.set_focus();
            }
        }
        Ok(())
    }

    /// Create the quick panel on first use. Idempotent.
    pub fn ensure_quick(&self) -> Result<(), String> {
        if lock(&self.quick).is_some() {
            return Ok(());
        }
        let quick = match self.create_quick() {
            Ok(q) => q,
            Err(e) => {
                self.set_error(&e);
                return Err(e);
            }
        };
        let last = lock(&self.last).clone();
        *lock(&self.quick) = Some(quick);
        if !last.is_empty() {
            self.evaluate_quick(&format!(
                "window.__floating && window.__floating.state({last});"
            ));
        }
        Ok(())
    }

    fn create_quick(&self) -> Result<Quick, String> {
        let window = WindowBuilder::new()
            .with_title(TITLE_QUICK)
            .with_inner_size(LogicalSize::new(QUICK_DIP.0 as f64, QUICK_DIP.1 as f64))
            .with_resizable(false)
            .with_decorations(false)
            .with_transparent(true)
            .with_visible(false)
            .with_always_on_top(true)
            .with_skip_taskbar(true)
            // The panel types text: it must be focusable. It is the reason a
            // second window exists at all. It starts unfocused and is only
            // focused when the user explicitly opens it (`show_quick`).
            .with_focusable(true)
            .with_focused(false)
            .with_window_icon(self.icon.clone())
            .build(&self.target)
            .map_err(|e| format!("floating: quick window: {e}"))?;

        // A sane first position (centred on the primary monitor); UI-C
        // overrides it with `position_quick`.
        if let Some(monitor) = self.window.primary_monitor() {
            let size = window.outer_size();
            let mpos = monitor.position();
            let msize = monitor.size();
            let x = mpos.x + ((msize.width as i32 - size.width as i32) / 2).max(0);
            let y = mpos.y + ((msize.height as i32 - size.height as i32) / 2).max(0);
            window.set_outer_position(PhysicalPosition::new(x, y));
        }

        let ready = std::sync::Arc::new(AtomicBool::new(false));
        let webview = WebViewBuilder::new()
            .with_html(self.html.as_str())
            .with_transparent(true)
            .with_devtools(cfg!(debug_assertions))
            // Runs before the page scripts: the panel never follows the
            // snapshot's `surface`, it is always the quick view.
            .with_initialization_script(QUICK_INIT_SCRIPT)
            .with_ipc_handler({
                let p = self.proxy.clone();
                let flag = std::sync::Arc::clone(&ready);
                move |req| {
                    let parsed = serde_json::from_str::<Value>(req.body()).ok();
                    if let Some(v) = parsed.as_ref()
                        && v.get("cmd").and_then(Value::as_str) == Some("floating_ready")
                    {
                        flag.store(true, Ordering::SeqCst);
                    }
                    if let Some(v) = parsed {
                        let _ = p.send_event(MainMsg::IpcFloating(v));
                    }
                }
            })
            .build(&window)
            .map_err(|e| format!("floating: quick webview: {e}"))?;

        if !capture_escape_hatch()
            && let Err(e) = exclude_from_capture(&window)
        {
            eprintln!("{e}");
            self.capture_safe.store(false, Ordering::SeqCst);
        }

        Ok(Quick {
            window,
            webview,
            ready,
            visible: AtomicBool::new(false),
            previous_foreground: Mutex::new(None),
            last: Mutex::new(String::new()),
        })
    }

    fn notify_quick_closed(&self) {
        // Exactly the message the lead expects from a quick panel that went
        // away, so `Interaction` can close the QuickPanel surface.
        let _ = self
            .proxy
            .send_event(MainMsg::IpcFloating(json!({ "cmd": "quick_closed" })));
    }

    fn evaluate_primary(&self, js: &str) {
        if !self.is_ready() {
            return;
        }
        if let Some(webview) = self.webview.as_ref() {
            execute_script(webview, js);
        }
    }

    fn evaluate_quick(&self, js: &str) {
        let g = lock(&self.quick);
        if let Some(quick) = g.as_ref()
            && quick.ready.load(Ordering::SeqCst)
        {
            execute_script(&quick.webview, js);
        }
    }

    fn set_error(&self, message: &str) {
        eprintln!("{message}");
        *lock(&self.last_error) = Some(message.to_string());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn composition_replaces_both_marked_blocks() {
        let html = composed_html().expect("floating.html composes");
        // Exactly one style and one script block: the placeholder and the
        // assets must not both survive.
        assert_eq!(html.matches("<style>").count(), 1, "one style block");
        assert_eq!(html.matches("<script>").count(), 1, "one script block");
        assert!(html.contains("--accent: #2f8bfd"), "css is embedded");
        assert!(
            html.contains("window.__floating = {"),
            "js is embedded"
        );
        assert!(!html.contains(".placeholder"), "placeholder is gone");
        assert!(html.contains("id=\"view-quick\""), "markup is kept");
        // The markers stay as an obvious delimiter for the next reader.
        assert!(html.contains(STYLE_BEGIN) && html.contains(SCRIPT_END));
    }

    #[test]
    fn composition_keeps_the_script_after_the_markup() {
        let html = composed_html().expect("floating.html composes");
        let body = html.find("<body>").expect("body");
        let script = html.find(SCRIPT_BEGIN).expect("script marker");
        let close = html.find("</html>").expect("closing html");
        assert!(body < script && script < close);
    }

    #[test]
    fn a_missing_marker_is_an_error_not_a_silent_pass() {
        let err = splice(
            "<html></html>",
            "<!-- A -->",
            "<!-- B -->",
            "<style>",
            "</style>",
            "x",
        )
        .unwrap_err();
        assert!(err.contains("<!-- A -->"), "names the missing marker: {err}");
    }

    #[test]
    fn assets_cannot_end_their_own_block() {
        // These are the same checks `composed_html` makes; if an asset ever
        // grows a literal closing tag, the window would be corrupted.
        assert!(!FLOATING_CSS.to_ascii_lowercase().contains("</style"));
        assert!(!FLOATING_JS.to_ascii_lowercase().contains("</script"));
    }

    #[test]
    fn shell_sizes_match_the_contract() {
        assert_eq!(dip_for(VIEW_ICON), (44, 44));
        assert_eq!(dip_for(VIEW_CAPSULE), (320, 52));
        assert_eq!(dip_for(VIEW_QUICK), (480, 280));
        // Unknown view names fall back to the capsule instead of 0x0.
        assert_eq!(dip_for("nonsense"), (320, 52));
    }

    #[test]
    fn window_titles_are_distinct() {
        assert_ne!(TITLE_PRIMARY, TITLE_QUICK);
    }

    #[test]
    fn capture_and_listening_stay_visible_even_when_idle_hidden() {
        let streaming = json!({
            "screen": {"state": "streaming", "scope_label": "list.xlsx"},
            "mic": "off",
            "live_enabled": false
        });
        assert!(capture_active_in(&streaming.to_string()));
        assert_eq!(
            effective_surface(Surface::Hidden, false, true),
            Surface::Capsule,
            "idle hidden must not hide active screen capture"
        );
        assert_eq!(
            effective_surface(Surface::Icon, false, true),
            Surface::Capsule,
            "icon-disabled must not hide active screen capture"
        );
        for mic in ["listening", "starting"] {
            let s = json!({"screen": {"state": "off"}, "mic": mic, "live_enabled": false});
            assert!(capture_active_in(&s.to_string()), "mic={mic}");
            assert_eq!(effective_surface(Surface::Hidden, false, true), Surface::Capsule);
        }
        let live = json!({"screen": {"state": "off"}, "mic": "off", "live_enabled": true});
        assert!(capture_active_in(&live.to_string()));
        // Manager/QuickPanel keep their explicit surfaces.
        assert_eq!(effective_surface(Surface::Manager, false, true), Surface::Manager);
        assert_eq!(effective_surface(Surface::QuickPanel, false, true), Surface::QuickPanel);
    }

    #[test]
    fn idle_without_capture_respects_hidden_and_icon_preferences() {
        let idle = json!({
            "screen": {"state": "off"},
            "mic": "off",
            "live_enabled": false
        });
        assert!(!capture_active_in(&idle.to_string()));
        assert_eq!(effective_surface(Surface::Hidden, false, false), Surface::Hidden);
        assert_eq!(effective_surface(Surface::Icon, true, false), Surface::Icon);
        assert_eq!(effective_surface(Surface::Icon, false, false), Surface::Hidden);
        assert_eq!(capture_active_in(""), false);
        assert_eq!(capture_active_in("not json"), false);
        // Authorized-but-not-streaming is not an active capture.
        let authorized = json!({"screen": {"state": "authorized"}, "mic": "off"});
        assert!(!capture_active_in(&authorized.to_string()));
    }

    #[test]
    fn shipped_ui_has_no_fake_task_mock_and_shows_capture_chip() {
        // The standalone preview must not present a mock running task.
        assert!(!FLOATING_JS.contains("source: 'aivela'"));
        assert!(!FLOATING_JS.contains("function sample("));
        assert!(FLOATING_HTML.contains("id=\"cap-screen\""));
        assert!(FLOATING_HTML.contains("id=\"q-capture\""));
        // The overlay must not guess 1920x1080 positioning when mapping is absent.
        let overlay = include_str!("../ui/overlay.html");
        assert!(overlay.contains("validMapping"));
        assert!(!overlay.contains("region: [0, 0, 1920, 1080]"));
    }
}
