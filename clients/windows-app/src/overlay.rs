//! Path 2 of the overlay protocol (integration contract §9): annotations.
//!
//! Path 1 stays in `main.rs`: the v1 `Draw` shapes carry frame pixels plus the
//! capture `mapping`/`origin` (`window.__overlay.add`). Path 2 is absolute
//! **global physical pixels**, keyed by `annotation_id`, with a
//! `generation`/`seq` ordering and a TTL (`window.__overlay.upsert`).
//!
//! This module is pure. [`validate`] range-checks an annotation against the
//! overlay bounds; [`script_for`] turns a command into the browser line that
//! `main.rs` executes on the overlay WebView through the same guarded
//! `evaluate_script` as the `Draw` shapes.
//!
//! ## Accepted inputs
//!
//! [`script_for`] takes a `serde_json::Value` in one of three shapes:
//!
//! - an IPC message with an `op` field: `upsert` (an [`Annotation`] in the
//!   §9 camelCase shape, or that object serialised as a string under
//!   `annotation`), `remove` (`annotation_id`, `id` accepted), `clear`
//!   (`gen`/`seq`; `generation` accepted for `gen`) and `origin`
//!   (`{"op":"origin","origin":[x,y]}`: the window origin in global physical
//!   pixels);
//! - a bare §9 upsert object (has a `rect` object, no `op`);
//! - a captured `ipc:script …` line from a UI-G `evaluate_script` log, e.g.
//!   `ipc:script window.__overlay.upsert({...});`, returned as the same call
//!   for replay.
//!
//! Anything else is `None`. Every value is serialised with `serde_json` (no
//! hand-built JSON) and then made safe for an inline `<script>`: `<` becomes
//! `\u003c`, so a label containing `</script>` cannot close the element, and
//! U+2028/U+2029 become escapes. JSON readers see the same string.
//!
//! ## Where the ordering state lives
//!
//! `overlay.html` owns the clock and the ordering: the current `generation`,
//! the last `seq`, the last clear `seq` and the `id → annotation` map. An
//! upsert is dropped there when its `generation` is behind the held one or
//! its `seq` is not newer than the held one, and every upsert is ignored
//! after a `clear(gen, seq)` with `seq <= clear.seq`; out-of-bounds rects are
//! ignored too. `selfTest()` reports the kept, removed, stale and ignored
//! counts. Rust checks that fields are well formed and that the rectangle
//! touches this window.

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

/// Annotation lifetime when `ttl_ms` is absent or unusable (contract §9).
pub const DEFAULT_TTL_MS: u64 = 1200;

/// Longest accepted `annotation_id`, in bytes.
pub const MAX_ID_BYTES: usize = 128;

/// Longest accepted label, in bytes (the overlay also caps it after
/// measuring).
pub const MAX_LABEL_BYTES: usize = 512;

/// Longest annotation lifetime accepted: one day in milliseconds.
pub const MAX_TTL_MS: u64 = 86_400_000;

/// A rectangle in physical pixels.
///
/// UI-C's `placement.rs` has its own rectangle for window placement. When
/// the lead says so, reuse that type here (same `x, y, w, h` in physical
/// pixels) and delete this one; `overlay.html` only sees the plain object
/// `{"x","y","w","h"}`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rect {
    pub x: i32,
    pub y: i32,
    pub w: i32,
    pub h: i32,
}

impl Rect {
    pub const fn new(x: i32, y: i32, w: i32, h: i32) -> Rect {
        Rect { x, y, w, h }
    }

    /// Right edge, exclusive; widened so `x + w` cannot overflow.
    fn right(&self) -> i64 {
        i64::from(self.x) + i64::from(self.w)
    }

    /// Bottom edge, exclusive; widened so `y + h` cannot overflow.
    fn bottom(&self) -> i64 {
        i64::from(self.y) + i64::from(self.h)
    }
}

/// One absolute-pixel annotation (contract §9 `upsert`).
///
/// The lead's `SessionEvent::Overlay` envelope carries `task_id`; the
/// overlay never draws it, so it is not repeated here.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Annotation {
    /// The wire key is `annotation_id` (contract section 9); the Rust field
    /// keeps the shorter name.
    #[serde(rename = "annotation_id")]
    pub id: String,
    /// Global physical pixels.
    pub rect: Rect,
    #[serde(default, deserialize_with = "lenient::label")]
    pub label: Option<String>,
    /// How the overlay draws it. `outline` is the default and the only
    /// style the contract requires; unknown styles fall back to it.
    #[serde(default, deserialize_with = "lenient::style")]
    pub style: String,
    #[serde(default, deserialize_with = "lenient::ttl")]
    pub ttl_ms: u64,
    pub generation: u64,
    pub seq: u64,
    #[serde(default)]
    pub task_revision: u64,
}

impl Annotation {
    /// The wire object `overlay.html` receives: `op` included, `rect` a plain
    /// `{x,y,w,h}` object in global physical pixels.
    pub fn to_command(&self) -> Value {
        json!({
            "op": "upsert",
            "annotation_id": self.id,
            "rect": self.rect,
            "label": self.label,
            "style": self.style,
            "ttl_ms": self.ttl_ms,
            "generation": self.generation,
            "seq": self.seq,
            "task_revision": self.task_revision,
        })
    }
}

/// Optional fields repair instead of rejecting: one odd field must not drop
/// an otherwise valid annotation. Required fields (`id`, `rect`,
/// `generation`, `seq`) reject the whole value when malformed.
mod lenient {
    use serde::{Deserialize, Deserializer};
    use serde_json::Value;

    use super::{DEFAULT_TTL_MS, MAX_LABEL_BYTES, MAX_TTL_MS};

    /// A string label; other JSON becomes its text (null drops it).
    pub fn label<'de, D: Deserializer<'de>>(de: D) -> Result<Option<String>, D::Error> {
        let v = Value::deserialize(de)?;
        Ok(match v {
            Value::Null => None,
            Value::String(s) => Some(s),
            other => Some(other.to_string()),
        }
        .map(|mut s| {
            if s.len() > MAX_LABEL_BYTES {
                let cut = (0..=MAX_LABEL_BYTES).rev().find(|i| s.is_char_boundary(*i)).unwrap_or(0);
                s.truncate(cut);
            }
            s
        }))
    }

    /// A non-empty style of at most 32 bytes; anything else is `outline`.
    pub fn style<'de, D: Deserializer<'de>>(de: D) -> Result<String, D::Error> {
        let v = Value::deserialize(de)?;
        Ok(match v.as_str().map(str::trim).filter(|s| !s.is_empty()) {
            Some(s) if s.len() <= 32 => s.to_string(),
            _ => "outline".to_string(),
        })
    }

    /// A positive number of milliseconds, capped at a day; anything else is
    /// the default (a bad TTL must not drop the annotation).
    pub fn ttl<'de, D: Deserializer<'de>>(de: D) -> Result<u64, D::Error> {
        let v = Value::deserialize(de)?;
        let ttl = v
            .as_u64()
            .or_else(|| v.as_f64().filter(|f| f.is_finite() && *f > 0.0).map(|f| f as u64))
            .filter(|t| *t > 0)
            .unwrap_or(DEFAULT_TTL_MS);
        Ok(ttl.min(MAX_TTL_MS))
    }
}

/// Why [`validate`] refused an annotation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Reject {
    /// The rectangle lies fully outside the overlay; nothing would be drawn.
    OutOfBounds,
    /// Zero or negative size, an empty or over-long id, or an edge that
    /// overflows the wire types.
    Invalid,
}

impl std::fmt::Display for Reject {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Reject::OutOfBounds => f.write_str("out of bounds"),
            Reject::Invalid => f.write_str("invalid"),
        }
    }
}

/// Validate an annotation against the overlay's physical bounds.
///
/// - `Invalid`: empty or over-long `id` (`> 128` bytes), non-positive `w`/`h`
///   or overlay size, or an edge past `i32::MAX`.
/// - `OutOfBounds`: `rect` does not touch `overlay` (an exclusive edge at or
///   beyond the other rectangle's edge on either axis). A rectangle partly
///   outside is accepted; `overlay.html` clips it through the canvas bounds.
///
/// Ordering (`generation`/`seq`/clear) is the overlay's business: it holds
/// the clock and the clear sequence. Callers that know the current pair may
/// compare first; the overlay drops anything stale anyway.
pub fn validate(a: &Annotation, overlay: Rect) -> Result<(), Reject> {
    if a.id.trim().is_empty() || a.id.len() > MAX_ID_BYTES || overlay.w <= 0 || overlay.h <= 0 {
        return Err(Reject::Invalid);
    }
    if a.rect.w <= 0 || a.rect.h <= 0 {
        return Err(Reject::Invalid);
    }
    let (right, bottom) = (a.rect.right(), a.rect.bottom());
    if right > i64::from(i32::MAX) || bottom > i64::from(i32::MAX) {
        return Err(Reject::Invalid);
    }
    // Reject a rect that is entirely outside this window. A rect that
    // merely starts exactly on the right/bottom edge has no overlap at all
    // and is outside too (exclusive edges); one that starts inside and runs
    // past the edge is kept — the overlay clips it and the browser drops the
    // off-canvas part, so a slightly overshooting target stays visible.
    if right <= i64::from(overlay.x) || bottom <= i64::from(overlay.y) {
        return Err(Reject::OutOfBounds); // no left/top overlap
    }
    if i64::from(a.rect.x) >= overlay.right() || i64::from(a.rect.y) >= overlay.bottom() {
        return Err(Reject::OutOfBounds); // starts on or past the right/bottom edge
    }
    // An edge landing exactly on the overlay's edge has zero overlap: outside.
    if right == overlay.right() || bottom == overlay.bottom() {
        return Err(Reject::OutOfBounds);
    }
    Ok(())
}

/// The overlay window's physical bounds as `main.rs` holds them
/// (`ov_x, ov_y, ov_w, ov_h`). Dimensions clamp to at least one pixel.
pub fn bounds(x: i32, y: i32, w: u32, h: u32) -> Rect {
    let w = i32::try_from(w).unwrap_or(i32::MAX).max(1);
    let h = i32::try_from(h).unwrap_or(i32::MAX).max(1);
    Rect::new(x, y, w, h)
}

/// The physical rectangle a drawing/annotation command targets, when it
/// carries one: an absolute `rect` object (path 2 / `OverlayCommand::Upsert`)
/// or a capture `mapping.region` array (path 1 `Draw`). Used by the lead to
/// choose the monitor the overlay should cover; `None` means the command has
/// no target hint and the caller keeps its current monitor.
pub fn target_rect(command: &Value) -> Option<crate::placement::Rect> {
    if let Some(r) = command.get("rect").and_then(Value::as_object) {
        let x = r.get("x").and_then(Value::as_i64)?;
        let y = r.get("y").and_then(Value::as_i64)?;
        let w = r.get("w").and_then(Value::as_i64)?;
        let h = r.get("h").and_then(Value::as_i64)?;
        if w > 0 && h > 0 {
            return Some(crate::placement::Rect::new(
                i32::try_from(x).ok()?,
                i32::try_from(y).ok()?,
                i32::try_from(w).ok()?,
                i32::try_from(h).ok()?,
            ));
        }
    }
    let region = command.get("mapping")?.get("region")?.as_array()?;
    let [x, y, w, h] = region.as_slice() else {
        return None;
    };
    let x = i32::try_from(x.as_i64()?).ok()?;
    let y = i32::try_from(y.as_i64()?).ok()?;
    let w = i32::try_from(w.as_i64()?).ok()?;
    let h = i32::try_from(h.as_i64()?).ok()?;
    (w > 0 && h > 0).then(|| crate::placement::Rect::new(x, y, w, h))
}

/// Like [`script_for`], but refuses an upsert whose rect does not touch the
/// current overlay bounds (contract section 9). Non-upsert commands delegate
/// unchanged. `main.rs` should call this with the overlay's current rect.
pub fn script_for_in(command: &Value, overlay: Rect) -> Option<String> {
    if let Some(op) = command.get("op").and_then(Value::as_str)
        && op.trim().eq_ignore_ascii_case("upsert")
    {
        let a = annotation_of(command)?;
        return validate(&a, overlay).ok().map(|_| upsert_script(a));
    }
    if command.get("op").is_none() && command.get("rect").is_some_and(Value::is_object) {
        let a = annotation_of(command)?;
        return validate(&a, overlay).ok().map(|_| upsert_script(a));
    }
    script_for(command)
}

/// Map a command to the line `main.rs` runs on the overlay WebView, or `None`
/// when the value is not an overlay command this module produces.
pub fn script_for(command: &Value) -> Option<String> {
    if let Some(op) = command.get("op").and_then(Value::as_str) {
        return match op.trim().to_ascii_lowercase().as_str() {
            "upsert" => Some(upsert_script(annotation_of(command)?)),
            "remove" => Some(remove_script(id_of(command)?)),
            "clear" => Some(clear_script(gen_of(command)?, seq_of(command)?)),
            "origin" => {
                let [x, y] = pair_of(command.get("origin"))?;
                Some(origin_script(x, y))
            }
            _ => None,
        };
    }
    if command.get("rect").is_some_and(Value::is_object) {
        return Some(upsert_script(annotation_of(command)?));
    }
    captured_line(command)
}

/// An [`Annotation`] from an `upsert` object or from an `annotation` string.
fn annotation_of(v: &Value) -> Option<Annotation> {
    // A zero-area rect is not an annotation (validate() would say so later;
    // refusing it here keeps a bad command off the WebView entirely).
    if let Some(rect) = v.get("rect") {
        let w = rect.get("w").and_then(Value::as_i64).unwrap_or(0);
        let h = rect.get("h").and_then(Value::as_i64).unwrap_or(0);
        if w <= 0 || h <= 0 {
            return None;
        }
    }
    match v.get("annotation").and_then(Value::as_str) {
        Some(text) => serde_json::from_str(text).ok(),
        None => serde_json::from_value(v.clone()).ok(),
    }
}

fn id_of(v: &Value) -> Option<String> {
    let id = v.get("annotation_id").or_else(|| v.get("id"))?;
    id.as_str().filter(|s| !s.is_empty()).map(str::to_string)
}

fn gen_of(v: &Value) -> Option<u64> {
    v.get("gen").or_else(|| v.get("generation"))?.as_u64()
}

fn seq_of(v: &Value) -> Option<u64> {
    v.get("seq")?.as_u64()
}

fn pair_of(v: Option<&Value>) -> Option<[i32; 2]> {
    let [x, y] = v?.as_array()?.as_slice() else {
        return None;
    };
    Some([i32::try_from(x.as_i64()?).ok()?, i32::try_from(y.as_i64()?).ok()?])
}

fn upsert_script(a: Annotation) -> String {
    format!(
        "window.__overlay && window.__overlay.upsert({});",
        escape_inline_script(&to_json(&a.to_command()))
    )
}

fn remove_script(id: String) -> String {
    let arg = to_json(&Value::String(id));
    format!("window.__overlay && window.__overlay.remove({});", escape_inline_script(&arg))
}

fn clear_script(generation: u64, seq: u64) -> String {
    format!("window.__overlay && window.__overlay.clear({generation}, {seq});")
}

fn origin_script(x: i32, y: i32) -> String {
    format!("window.__overlay && window.__overlay.setOrigin([{x}, {y}]);")
}

fn to_json(v: &Value) -> String {
    serde_json::to_string(v).unwrap_or_else(|_| "null".to_string())
}

/// Make serialised JSON safe to place inside an inline `<script>`.
///
/// `<` becomes `\u003c` (so `</script>` cannot close the element and `<!--`
/// cannot open a comment) and U+2028/U+2029 become escapes (line terminators
/// in older JS engines). These are escapes inside JSON strings or between
/// tokens, so the parsed value is unchanged.
pub fn escape_inline_script(json: &str) -> String {
    let mut out = String::with_capacity(json.len() + 8);
    for ch in json.chars() {
        match ch {
            '\u{2028}' => out.push_str("\\u2028"),
            '\u{2029}' => out.push_str("\\u2029"),
            '<' => out.push_str("\\u003c"),
            _ => out.push(ch),
        }
    }
    out
}

/// Replay the overlay call in a captured `ipc:script` line, unchanged.
fn captured_line(v: &Value) -> Option<String> {
    let call = v.as_str()?.trim().strip_prefix("ipc:script ")?.trim();
    let body = call
        .strip_suffix(';')
        .or_else(|| call.strip_suffix("</script>"))
        .unwrap_or(call)
        .trim_end();
    let known = ["upsert(", "remove(", "clear(", "setOrigin(", "add("]
        .iter()
        .any(|c| body.contains(c));
    (body.starts_with("window.__overlay") && known).then(|| format!("{body};"))
}

/// Make the overlay window click-through, non-activating and excluded from
/// screen capture, using the HWND tao owns (never a title lookup).
///
/// - `WS_EX_TRANSPARENT | WS_EX_LAYERED` make mouse input pass through.
/// - `WS_EX_NOACTIVATE` keeps clicking the overlay from taking focus.
/// - `WS_EX_TOOLWINDOW` keeps it out of the task switcher.
/// - `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` is applied and then
///   **verified** with `GetWindowDisplayAffinity`. If the OS refuses it, the
///   function returns an error so the caller never shows a capturable overlay.
///
/// `exclude_capture` is false only for the debug escape hatch
/// (`FREEFALL_OVERLAY_CAPTURABLE=1`); click-through styles are still applied.
#[cfg(windows)]
#[allow(dead_code)]
pub fn setup_overlay_window(
    window: &tao::window::Window,
    exclude_capture: bool,
) -> Result<(), String> {
    use tao::platform::windows::WindowExtWindows;
    use windows::Win32::Foundation::HWND;
    use windows::Win32::UI::WindowsAndMessaging::{
        GWL_EXSTYLE, GetWindowLongPtrW, SWP_FRAMECHANGED, SWP_NOACTIVATE,
        SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, SetWindowDisplayAffinity, SetWindowLongPtrW,
        SetWindowPos, WDA_EXCLUDEFROMCAPTURE, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW,
        WS_EX_TRANSPARENT,
    };

    let raw = WindowExtWindows::hwnd(window);
    if raw == 0 {
        return Err("overlay: window has no HWND yet".into());
    }
    let hwnd = HWND(raw as *mut core::ffi::c_void);
    let wanted = (WS_EX_TRANSPARENT.0
        | WS_EX_LAYERED.0
        | WS_EX_NOACTIVATE.0
        | WS_EX_TOOLWINDOW.0) as isize;
    // SAFETY: `hwnd` is the live window owned by tao on this UI thread.
    unsafe {
        let current = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        let updated = current | wanted;
        if updated != current {
            SetWindowLongPtrW(hwnd, GWL_EXSTYLE, updated);
            let _ = SetWindowPos(
                hwnd,
                None,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            );
        }
        // Verify the styles actually stuck (GetWindowLongPtrW reads them back).
        let now = GetWindowLongPtrW(hwnd, GWL_EXSTYLE) as u32;
        let missing = (WS_EX_TRANSPARENT.0
            | WS_EX_NOACTIVATE.0
            | WS_EX_TOOLWINDOW.0)
            & !now;
        if missing != 0 {
            return Err(format!("overlay: click-through styles missing (mask {missing:#x})"));
        }
        if !exclude_capture {
            return Ok(());
        }
        SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
            .map_err(|e| format!("overlay: SetWindowDisplayAffinity: {e}"))?;
        verify_capture_exclusion_hwnd(hwnd)?;
    }
    Ok(())
}

#[cfg(windows)]
fn verify_capture_exclusion_hwnd(hwnd: windows::Win32::Foundation::HWND) -> Result<(), String> {
    use windows::Win32::UI::WindowsAndMessaging::{GetWindowDisplayAffinity, WDA_EXCLUDEFROMCAPTURE};
    let mut affinity = 0u32;
    // SAFETY: valid out-parameter.
    unsafe { GetWindowDisplayAffinity(hwnd, &mut affinity) }
        .map_err(|e| format!("overlay: GetWindowDisplayAffinity: {e}"))?;
    if affinity != WDA_EXCLUDEFROMCAPTURE.0 {
        return Err(format!(
            "overlay: capture exclusion not active (affinity {affinity}, wanted {})",
            WDA_EXCLUDEFROMCAPTURE.0
        ));
    }
    Ok(())
}

/// Whether this window is currently excluded from capture. The caller must
/// hide the overlay when this is false.
#[cfg(windows)]
#[allow(dead_code)]
pub fn window_is_capture_excluded(window: &tao::window::Window) -> bool {
    use tao::platform::windows::WindowExtWindows;
    use windows::Win32::Foundation::HWND;
    let raw = WindowExtWindows::hwnd(window);
    if raw == 0 {
        return false;
    }
    let hwnd = HWND(raw as *mut core::ffi::c_void);
    verify_capture_exclusion_hwnd(hwnd).is_ok()
}

#[cfg(not(windows))]
#[allow(dead_code)]
pub fn setup_overlay_window(
    _window: &tao::window::Window,
    _exclude_capture: bool,
) -> Result<(), String> {
    Err("overlay: window styles are Windows-only".into())
}

#[cfg(not(windows))]
#[allow(dead_code)]
pub fn window_is_capture_excluded(_window: &tao::window::Window) -> bool {
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    const OVERLAY: Rect = Rect::new(0, 0, 1920, 1080);

    fn ann(id: &str, x: i32, y: i32, w: i32, h: i32, generation: u64, seq: u64) -> Annotation {
        Annotation {
            id: id.to_string(),
            rect: Rect::new(x, y, w, h),
            label: None,
            style: "outline".to_string(),
            ttl_ms: DEFAULT_TTL_MS,
            generation,
            seq,
            task_revision: 2,
        }
    }

    fn upsert(a: &Annotation) -> Value {
        json!({
            "op": "upsert",
            "annotation_id": a.id,
            "task_id": "task-1",
            "task_revision": a.task_revision,
            "generation": a.generation,
            "seq": a.seq,
            "rect": {"x": a.rect.x, "y": a.rect.y, "w": a.rect.w, "h": a.rect.h},
            "label": a.label,
            "style": a.style,
            "ttl_ms": a.ttl_ms,
        })
    }

    /// How many `window.__overlay.upsert(` calls a script carries.
    fn upsert_calls(script: &str) -> usize {
        script.matches("window.__overlay.upsert(").count()
    }

    /// The one JSON argument of an `upsert` script, parsed back.
    fn upsert_arg(script: &str) -> Value {
        let start = script.find("upsert(").unwrap() + "upsert(".len();
        let end = script.rfind(')').unwrap();
        let arg = &script[start..end];
        // `\u003c` is valid JSON already; the escape left it parseable.
        serde_json::from_str(arg).unwrap()
    }

    // Now the behaviour tests.

    #[test]
    fn duplicate_id_is_a_replace() {
        let first = ann("guide-1", 100, 100, 88, 32, 12, 41);
        let moved = Annotation {
            rect: Rect::new(300, 200, 120, 40),
            seq: 42,
            ..first.clone()
        };
        let a = script_for(&upsert(&first)).unwrap();
        let b = script_for(&upsert(&moved)).unwrap();
        assert_eq!(upsert_calls(&a), 1);
        assert_eq!(upsert_calls(&b), 1);
        let cmd_a = upsert_arg(&a);
        let cmd_b = upsert_arg(&b);
        // Same key, the later rectangle and seq: the page's Map replaces in
        // place instead of appending a second item.
        assert_eq!(cmd_a["annotation_id"], "guide-1");
        assert_eq!(cmd_b["annotation_id"], "guide-1");
        assert_eq!(cmd_a["rect"], json!({"x": 100, "y": 100, "w": 88, "h": 32}));
        assert_eq!(cmd_b["rect"], json!({"x": 300, "y": 200, "w": 120, "h": 40}));
        assert_eq!(cmd_b["seq"], 42);
        assert_eq!(cmd_b["ttl_ms"], 1200);
    }

    #[test]
    fn remove_serialises_the_id() {
        let s = script_for(&json!({"op": "remove", "annotation_id": "guide-1"})).unwrap();
        assert_eq!(s, "window.__overlay && window.__overlay.remove(\"guide-1\");");
        let s = script_for(&json!({"op": "remove", "id": "guide-\"2\""})).unwrap();
        assert_eq!(s, "window.__overlay && window.__overlay.remove(\"guide-\\\"2\\\"\");");
        assert!(script_for(&json!({"op": "remove"})).is_none());
        assert!(script_for(&json!({"op": "remove", "annotation_id": ""})).is_none());
        assert!(script_for(&json!({"op": "remove", "annotation_id": 7})).is_none());
    }

    #[test]
    fn clear_carries_gen_and_seq() {
        let s = script_for(&json!({"op": "clear", "gen": 12, "seq": 50})).unwrap();
        assert_eq!(s, "window.__overlay && window.__overlay.clear(12, 50);");
        let s = script_for(&json!({"op": "clear", "generation": 12, "seq": 0})).unwrap();
        assert_eq!(s, "window.__overlay && window.__overlay.clear(12, 0);");
        assert!(script_for(&json!({"op": "clear", "gen": 12})).is_none());
    }

    #[test]
    fn origin_sets_window_position() {
        let s = script_for(&json!({"op": "origin", "origin": [-1920, 80]})).unwrap();
        assert_eq!(s, "window.__overlay && window.__overlay.setOrigin([-1920, 80]);");
        assert!(script_for(&json!({"op": "origin", "origin": [0]})).is_none());
        assert!(script_for(&json!({"op": "origin", "origin": [0, 1.5]})).is_none());
    }

    #[test]
    fn zero_size_is_invalid() {
        for (w, h) in [(0, 32), (88, 0), (-5, 32), (88, -1)] {
            let a = ann("guide-1", 100, 100, w, h, 12, 41);
            assert_eq!(validate(&a, OVERLAY), Err(Reject::Invalid), "w={w} h={h}");
            let bad = Annotation {
                id: " ".to_string(),
                ..ann("guide-1", 100, 100, 88, 32, 12, 41)
            };
            assert_eq!(validate(&bad, OVERLAY), Err(Reject::Invalid));
            let long = ann(&"x".repeat(MAX_ID_BYTES + 1), 100, 100, 88, 32, 12, 41);
            assert_eq!(validate(&long, OVERLAY), Err(Reject::Invalid));
        }
    }

    #[test]
    fn rect_fully_outside_is_out_of_bounds() {
        // Overlay origin is the primary monitor at (0,0).
        for (x, y, w, h) in [(1920, 100, 10, 10), (-10, 100, 10, 10), (100, 1080, 10, 10), (100, -10, 10, 10)] {
            let a = ann("guide-1", x, y, w, h, 12, 41);
            assert_eq!(validate(&a, OVERLAY), Err(Reject::OutOfBounds), "x={x} y={y}");
        }
        // Touching the right edge exactly is outside (exclusive edges).
        assert_eq!(validate(&ann("g", 1910, 10, 10, 10, 1, 1), OVERLAY), Err(Reject::OutOfBounds));
        // One pixel of overlap is inside; the caller/browser clips the rest.
        assert_eq!(validate(&ann("g", 1919, 10, 10, 10, 1, 1), OVERLAY), Ok(()));
        assert_eq!(validate(&ann("g", -5, -5, 10, 10, 1, 1), OVERLAY), Ok(()));
        // A secondary monitor left of the primary: origin follows the window.
        let left = bounds(-1920, 0, 1920, 1080);
        assert_eq!(validate(&ann("g", -1900, 100, 20, 20, 1, 1), left), Ok(()));
        assert_eq!(validate(&ann("g", 10, 100, 20, 20, 1, 1), left), Err(Reject::OutOfBounds));
    }

    #[test]
    fn edges_cannot_overflow() {
        let a = ann("guide-1", i32::MAX - 5, 100, 10, 10, 12, 41);
        assert_eq!(validate(&a, OVERLAY), Err(Reject::Invalid));
    }

    #[test]
    fn script_escapes_a_label_containing_script_tag() {
        let mut a = ann("guide-1", 1050, 426, 88, 32, 12, 41);
        a.label = Some("</script><img src=x onerror=alert(1)>".to_string());
        let s = script_for(&upsert(&a)).unwrap();
        assert!(!s.contains("</script>"), "{s}");
        assert!(!s.contains("<img"), "{s}");
        assert!(s.contains("\\u003c/script>"), "{s}");
        assert_eq!(upsert_arg(&s)["label"], "</script><img src=x onerror=alert(1)>");
        // Line terminators are escaped too.
        let mut b = a.clone();
        b.label = Some("a\u{2028}b\u{2029}c".to_string());
        let s = script_for(&upsert(&b)).unwrap();
        assert!(!s.contains('\u{2028}') && !s.contains('\u{2029}'));
        assert_eq!(upsert_arg(&s)["label"], "a\u{2028}b\u{2029}c");
    }

    #[test]
    fn script_round_trips_the_upsert_shape() {
        let s = script_for(&upsert(&ann("guide-1", 1050, 426, 88, 32, 12, 41))).unwrap();
        assert!(s.starts_with("window.__overlay && window.__overlay.upsert({") && s.ends_with(");"));
        let back = upsert_arg(&s);
        assert_eq!(back["op"], "upsert");
        assert_eq!(back["annotation_id"], "guide-1");
        assert_eq!(back["generation"], 12);
        assert_eq!(back["seq"], 41);
        assert_eq!(back["rect"], json!({"x": 1050, "y": 426, "w": 88, "h": 32}));
        assert_eq!(back["style"], "outline");
        assert_eq!(back["label"], Value::Null);
        assert_eq!(Annotation::deserialize(&back).unwrap().id, "guide-1");
        // A JSON-string annotation and a stringified ipc line work as well.
        let text = serde_json::to_string(&ann("guide-2", 10, 10, 20, 20, 3, 4)).unwrap();
        let s = script_for(&json!({"op": "upsert", "annotation": text})).unwrap();
        assert_eq!(upsert_arg(&s)["annotation_id"], "guide-2");
        let line = format!("ipc:script {s}");
        assert_eq!(script_for(&Value::String(line)).unwrap(), s);
    }

    #[test]
    fn annotation_json_is_lenient_only_where_documented() {
        let v = json!({
            "annotation_id": "guide-1", "generation": 12, "seq": 7,
            "rect": {"x": 1, "y": 2, "w": 3, "h": 4},
            "style": 42, "ttl_ms": "soon", "label": 5,
        });
        let a = Annotation::deserialize(&v).unwrap();
        assert_eq!(a.style, "outline");
        assert_eq!(a.ttl_ms, DEFAULT_TTL_MS);
        assert_eq!(a.label.as_deref(), Some("5"));
        // Required fields still reject.
        assert!(annotation_of(&json!({"annotation_id": "g", "seq": 1, "rect": {"x": 0, "y": 0, "w": 1, "h": 1}})).is_none());
        assert!(
            annotation_of(&json!({"annotation_id": "g", "generation": 1, "seq": 1, "rect": {"x": 0, "y": 0, "w": 0, "h": 1}}))
                .is_none()
        );
    }

    #[test]
    fn script_for_in_rejects_rects_outside_the_overlay() {
        let inside = ann("guide-1", 100, 100, 88, 32, 12, 41);
        let ok = script_for_in(&upsert(&inside), OVERLAY).expect("inside");
        assert!(ok.starts_with("window.__overlay && window.__overlay.upsert("));
        let outside = ann("guide-2", 2500, 100, 88, 32, 12, 42);
        assert!(script_for_in(&upsert(&outside), OVERLAY).is_none());
        // Negative-coordinate monitor: the same physical rect is valid here.
        let left = bounds(-1920, 0, 1920, 1080);
        let on_left = ann("guide-3", -1000, 200, 88, 32, 12, 43);
        assert!(script_for_in(&upsert(&on_left), left).is_some());
        assert!(script_for_in(&upsert(&on_left), OVERLAY).is_none());
        // Non-upsert commands still pass through.
        assert!(script_for_in(&json!({"op":"clear","gen":1,"seq":2}), OVERLAY).is_some());
        assert!(script_for_in(&json!({"op":"remove","annotation_id":"g"}), OVERLAY).is_some());
    }

    #[test]
    fn target_rect_comes_from_rect_or_mapping_region() {
        let upsert_v = json!({"op":"upsert","rect":{"x":-1000,"y":200,"w":88,"h":32}});
        assert_eq!(target_rect(&upsert_v), Some(crate::placement::Rect::new(-1000, 200, 88, 32)));
        let draw = json!({
            "shape":"point",
            "mapping":{"region":[-1920,0,1920,1080],"frame":[1920,1080]},
            "params":{"x":10,"y":10}
        });
        assert_eq!(target_rect(&draw), Some(crate::placement::Rect::new(-1920, 0, 1920, 1080)));
        // Malformed / missing hints yield None instead of a guessed 1920x1080.
        assert!(target_rect(&json!({"mapping":{"region":[0,0,0,0],"frame":[0,0]}})).is_none());
        assert!(target_rect(&json!({"shape":"clear"})).is_none());
        assert!(target_rect(&json!({"rect":{"x":0,"y":0,"w":-1,"h":5}})).is_none());
    }

    #[cfg(windows)]
    #[test]
    fn overlay_setup_rejects_a_missing_hwnd() {
        // A null handle is refused before any Win32 call; proves the entry
        // point compiles and never guesses a window by title.
        use windows::Win32::Foundation::HWND;
        assert!(verify_capture_exclusion_hwnd(HWND(std::ptr::null_mut())).is_err());
    }

    #[test]
    fn unknown_commands_have_no_script() {
        for v in [
            json!({"op": "explode"}),
            json!({"cmd": "ready"}),
            json!({"shape": "point", "params": {"x": 1, "y": 2}}),
            Value::String("ipc:script alert(1);".to_string()),
            Value::Null,
        ] {
            assert!(script_for(&v).is_none(), "{v}");
        }
    }
}
