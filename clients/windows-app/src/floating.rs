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
#[cfg(windows)]
fn exclude_from_capture(window: &Window) -> Result<(), String> {
    use tao::platform::windows::WindowExtWindows;
    use windows::Win32::Foundation::HWND;
    use windows::Win32::UI::WindowsAndMessaging::{SetWindowDisplayAffinity, WDA_EXCLUDEFROMCAPTURE};

    let raw = window.hwnd();
    if raw == 0 {
        return Err("floating: window has no HWND yet".into());
    }
    // SAFETY: `raw` is the HWND tao created for this window on this thread and
    // the window is alive for as long as `window` is.
    unsafe { SetWindowDisplayAffinity(HWND(raw as *mut core::ffi::c_void), WDA_EXCLUDEFROMCAPTURE) }
        .map_err(|e| format!("floating: SetWindowDisplayAffinity: {e}"))
}

#[cfg(not(windows))]
fn exclude_from_capture(_window: &Window) -> Result<(), String> {
    Err("floating: capture exclusion is Windows-only".into())
}

/// The lazily created, focusable quick panel.
struct Quick {
    window: Window,
    webview: WebView,
    ready: std::sync::Arc<AtomicBool>,
    visible: AtomicBool,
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
            // window precisely because of this flag.
            .with_focusable(false)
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

        if std::env::var_os("FREEFALL_FLOATING_CAPTURABLE").is_none()
            && let Err(e) = exclude_from_capture(&window)
        {
            eprintln!("{e}");
        }

        Ok(Floating {
            window,
            webview: Some(webview),
            quick: Mutex::new(None),
            ready,
            last: Mutex::new(String::new()),
            last_size: AtomicU64::new(u64::MAX),
            active_quick: AtomicBool::new(false),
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
        if !self.is_ready() {
            return;
        }
        let json = snapshot.to_string();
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
            self.window.set_outer_position(PhysicalPosition::new(x, y));
            if w > 0 && h > 0 {
                self.last_size
                    .store(((w as u64) << 32) | h as u64, Ordering::SeqCst);
                self.window.set_inner_size(PhysicalSize::new(w, h));
            }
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

    /// Hide the quick panel without closing it, resetting the JS input.
    pub fn hide_quick(&self) {
        self.active_quick.store(false, Ordering::SeqCst);
        // The guard is released before the script runs: `evaluate_quick`
        // takes the same lock, and `std::sync::Mutex` is not re-entrant.
        let hidden = {
            let mut guard = lock(&self.quick);
            match guard.as_mut() {
                Some(quick) if quick.visible.swap(false, Ordering::SeqCst) => {
                    quick.window.set_visible(false);
                    true
                }
                _ => false,
            }
        };
        if hidden {
            self.evaluate_quick("window.__floating && window.__floating.quick_closed();");
        }
    }

    /// Give this module first refusal on a window event. Returns true when the
    /// event was consumed (close requests become hide; a quick panel that lost
    /// focus hides and reports `quick_closed`).
    pub fn handle_window_event(&self, window_id: WindowId, event: &WindowEvent) -> bool {
        if window_id == self.window.id() {
            if matches!(event, WindowEvent::CloseRequested) {
                self.window.set_visible(false);
                return true;
            }
            return false;
        }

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
        self.resize_primary(dip_for(view));
        self.active_quick.store(false, Ordering::SeqCst);
        self.window.set_visible(true);
        // `mode` only switches the view; the next snapshot may switch it again
        // from its computed `surface`.
        self.evaluate_primary(&format!(
            "window.__floating && window.__floating.mode('{view}');"
        ));
        Ok(())
    }

    fn resize_primary(&self, dip: (u32, u32)) {
        let scale = self.window.scale_factor();
        let pw = (dip.0 as f64 * scale).round().max(1.0) as u32;
        let ph = (dip.1 as f64 * scale).round().max(1.0) as u32;
        let key = ((pw as u64) << 32) | ph as u64;
        if self.last_size.swap(key, Ordering::SeqCst) != key {
            self.window.set_inner_size(LogicalSize::new(
                dip.0 as f64,
                dip.1 as f64,
            ));
        }
    }

    fn show_quick(&self) -> Result<(), String> {
        self.ensure_quick()?;
        let g = lock(&self.quick);
        if let Some(quick) = g.as_ref() {
            self.active_quick.store(true, Ordering::SeqCst);
            let was_visible = quick.visible.swap(true, Ordering::SeqCst);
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
            // second window exists at all.
            .with_focusable(true)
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

        if std::env::var_os("FREEFALL_FLOATING_CAPTURABLE").is_none()
            && let Err(e) = exclude_from_capture(&window)
        {
            eprintln!("{e}");
        }

        Ok(Quick {
            window,
            webview,
            ready,
            visible: AtomicBool::new(false),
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
}
