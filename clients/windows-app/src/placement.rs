//! Pure screen-placement geometry for the floating UI and the confirmation card.
//!
//! Nothing in this module talks to Win32, tao or the event loop: every function
//! takes plain data ([`Rect`] in global physical pixels and a slice of
//! [`MonitorInfo`]) and returns plain data. The lead owns the Win32/tao side and
//! converts `Monitor` handles into [`MonitorInfo`] before calling in (see the
//! "caller conversion" note below).
//!
//! # Units
//!
//! Every coordinate here is a **global physical pixel** in the virtual-screen
//! space Windows uses for `SetWindowPos`: the primary monitor's top-left is
//! `(0, 0)` and secondary monitors may sit at negative `x` (left) or negative
//! `y` (above). DIP sizes are converted to physical pixels with the scale of
//! **that one monitor**, never the primary's.
//!
//! # Caller conversion (lead; not in this module)
//!
//! tao 0.38 exposes `Monitor::position()`, `Monitor::size()` and
//! `Monitor::scale_factor()` but **no work area**, so the lead builds
//! [`MonitorInfo`] from Win32:
//!
//! ```text
//! // EnumDisplayMonitors + GetMonitorInfoW (windows crate):
//! //   info.rcMonitor -> bounds
//! //   info.rcWork    -> work
//! //   info.dwFlags & MONITORINFOF_PRIMARY -> primary
//! // MonitorFromPoint / MonitorFromWindow for the target and pointer.
//! // id: a stable string. The HMONITOR value formatted as hex is stable for
//! // the life of the device; a device name + "\\\\.\\DISPLAY1" is stable
//! // across session restarts. Persist the id in the anchor.
//! ```
//!
//! `clients/windows/src/win/capture.rs` already enumerates monitors with
//! `GetMonitorInfoW` and sorts the primary first; the app can reuse that shape
//! (or the same calls with `SPI_GETWORKAREA` for the primary-only fallback).

// A library module inside a binary crate: every item here is called from
// `main.rs` once the lead wires it, and until then `dead_code` would report
// each one. The tests exercise the whole surface, so the allow is deliberate.
#![allow(dead_code)]

use serde::{Deserialize, Serialize};

/// A rectangle in global physical pixels. `w`/`h` are extents, not exclusive
/// edges, so `right() == x + w`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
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

    /// No area. Used to detect a monitor whose work area could not be read.
    pub fn is_empty(&self) -> bool {
        self.w <= 0 || self.h <= 0
    }

    /// Exclusive right edge, saturating instead of overflowing.
    pub fn right(&self) -> i32 {
        self.x.saturating_add(self.w)
    }

    /// Exclusive bottom edge, saturating instead of overflowing.
    pub fn bottom(&self) -> i32 {
        self.y.saturating_add(self.h)
    }

    pub fn center(&self) -> (i32, i32) {
        (self.x.saturating_add(self.w / 2), self.y.saturating_add(self.h / 2))
    }

    /// Point-in-rect with exclusive right/bottom edges (Win32 `PtInRect`).
    pub fn contains(&self, x: i32, y: i32) -> bool {
        x >= self.x && y >= self.y && x < self.right() && y < self.bottom()
    }

    /// True when the two rectangles share area. Edges that merely touch do not
    /// count, so a card exactly beside a protected rect is legal.
    pub fn intersects(&self, other: &Rect) -> bool {
        self.x < other.right() && other.x < self.right() && self.y < other.bottom() && other.y < self.bottom()
    }

    /// Clamped overlap; empty when the rectangles do not intersect.
    pub fn intersection(&self, other: &Rect) -> Rect {
        let x = self.x.max(other.x);
        let y = self.y.max(other.y);
        let right = self.right().min(other.right());
        let bottom = self.bottom().min(other.bottom());
        Rect::new(x, y, (right - x).max(0), (bottom - y).max(0))
    }

    /// Area in square pixels; `i64` so two large monitors cannot overflow it.
    pub fn area(&self) -> i64 {
        self.w.max(0) as i64 * self.h.max(0) as i64
    }
}

/// One monitor as the placement code sees it.
///
/// `bounds` is the full monitor rectangle (`rcMonitor`) and `work` is the
/// taskbar-excluded area (`rcWork`). Both are global physical pixels. When
/// `bounds` is left at the default (empty) it falls back to `work`, and vice
/// versa, so a caller that only knows one of them still gets sane behaviour.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct MonitorInfo {
    /// Stable identifier persisted in [`Anchor::monitor`].
    pub id: String,
    /// `rcWork`: the area the shell allows windows in.
    pub work: Rect,
    /// Effective DPI / 96. `1.0` = 100 %, `1.5` = 150 %.
    pub scale: f64,
    /// `MONITORINFOF_PRIMARY`.
    pub primary: bool,
    /// `rcMonitor`: the full rectangle, work area included.
    #[serde(default)]
    pub bounds: Rect,
}

impl MonitorInfo {
    pub fn new(id: impl Into<String>, bounds: Rect, work: Rect, scale: f64, primary: bool) -> MonitorInfo {
        MonitorInfo {
            id: id.into(),
            work,
            scale,
            primary,
            bounds,
        }
    }

    /// Full monitor rectangle; falls back to the work area when unset.
    pub fn full_bounds(&self) -> Rect {
        if self.bounds.is_empty() { self.work } else { self.bounds }
    }

    /// Work area (taskbar excluded); falls back to the bounds when unset
    /// (auto-hide taskbar reads as `work == bounds` anyway).
    pub fn work_area(&self) -> Rect {
        if self.work.is_empty() { self.bounds } else { self.work }
    }
}

/// One of the four corners of the work area.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum Edge {
    RightBottom,
    RightTop,
    LeftBottom,
    LeftTop,
}

/// The placement API spells the "next legal corner" as a corner; it is the
/// same type as [`Edge`] so an anchor and a fallback share their vocabulary.
pub type Corner = Edge;

impl Edge {
    /// Clockwise order starting anywhere: right-bottom, left-bottom,
    /// left-top, right-top (screen coordinates, y down).
    pub const ALL: [Edge; 4] = [Edge::RightBottom, Edge::LeftBottom, Edge::LeftTop, Edge::RightTop];

    /// The next corner clockwise. "Next legal corner clockwise" walks
    /// right-bottom → left-bottom → left-top → right-top → right-bottom.
    pub fn next_clockwise(self) -> Edge {
        match self {
            Edge::RightBottom => Edge::LeftBottom,
            Edge::LeftBottom => Edge::LeftTop,
            Edge::LeftTop => Edge::RightTop,
            Edge::RightTop => Edge::RightBottom,
        }
    }

    pub fn is_right(self) -> bool {
        matches!(self, Edge::RightBottom | Edge::RightTop)
    }

    pub fn is_bottom(self) -> bool {
        matches!(self, Edge::RightBottom | Edge::LeftBottom)
    }

    /// Pick the corner a normalised (0..1) origin belongs to.
    pub fn from_normalized(x: f64, y: f64) -> Edge {
        let right = x >= 0.5;
        let bottom = y >= 0.5;
        match (right, bottom) {
            (true, true) => Edge::RightBottom,
            (true, false) => Edge::RightTop,
            (false, true) => Edge::LeftBottom,
            (false, false) => Edge::LeftTop,
        }
    }

    /// A representative normalised position for this corner (used when a
    /// caller has no measured position yet).
    pub fn normalized_hint(self) -> (f64, f64) {
        match self {
            Edge::RightBottom => (0.98, 0.98),
            Edge::LeftBottom => (0.02, 0.98),
            Edge::LeftTop => (0.02, 0.02),
            Edge::RightTop => (0.98, 0.02),
        }
    }
}

/// Saved placement, persisted in `Settings::floating_anchor`.
///
/// `x`/`y` are the window's origin normalised inside the monitor's work area,
/// where `0.0` is the left/top edge of the *available* range (work area minus
/// the window) and `1.0` the right/bottom edge. [`place_floating`] places from
/// `edge` (corner + 16 DIP inset) and only uses `monitor` as the preferred
/// monitor; [`Placement::to_anchor`] produces this value after a drag.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Anchor {
    pub edge: Edge,
    pub monitor: Option<String>,
    pub x: f64,
    pub y: f64,
}

impl Default for Anchor {
    fn default() -> Anchor {
        let (x, y) = Edge::RightBottom.normalized_hint();
        Anchor {
            edge: Edge::RightBottom,
            monitor: None,
            x,
            y,
        }
    }
}

impl Anchor {
    /// Anchor for a corner with no saved monitor.
    pub fn at(edge: Edge) -> Anchor {
        let (x, y) = edge.normalized_hint();
        Anchor {
            edge,
            monitor: None,
            x,
            y,
        }
    }

    /// Anchor for a corner on a named monitor.
    pub fn on_monitor(edge: Edge, monitor: impl Into<String>) -> Anchor {
        Anchor {
            monitor: Some(monitor.into()),
            ..Anchor::at(edge)
        }
    }
}

/// Where a window ended up.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Placement {
    /// Top-left in global physical pixels.
    pub origin: (i32, i32),
    /// Index into the `mons` slice that was passed in.
    pub monitor_index: usize,
    /// `None` when the requested anchor corner was used as-is. `Some(edge)`
    /// names the corner actually used: the next legal one clockwise when the
    /// requested corner collided with a protected rect, or the requested one
    /// again when every corner collided and the least-bad overlap was picked.
    pub fallback_corner: Option<Corner>,
}

impl Placement {
    /// The placed rectangle for a given physical size.
    pub fn rect(&self, size: (i32, i32)) -> Rect {
        Rect::new(self.origin.0, self.origin.1, size.0, size.1)
    }

    /// Persistable anchor: the monitor id plus the normalised origin inside
    /// that monitor's work area, rounded to 1/1000 so JSON stays stable.
    pub fn to_anchor(&self, mons: &[MonitorInfo], size: (i32, i32)) -> Anchor {
        let monitor = mons.get(self.monitor_index);
        let (id, work) = match monitor {
            Some(m) => (Some(m.id.clone()), m.work_area()),
            None => (None, Rect::default()),
        };
        if work.is_empty() {
            let edge = monitor.map(|_| Edge::RightBottom).unwrap_or_default();
            let (x, y) = edge.normalized_hint();
            return Anchor {
                edge,
                monitor: id,
                x,
                y,
            };
        }
        let span_x = (work.w - size.0).max(1) as f64;
        let span_y = (work.h - size.1).max(1) as f64;
        let x = ((self.origin.0 - work.x) as f64 / span_x).clamp(0.0, 1.0);
        let y = ((self.origin.1 - work.y) as f64 / span_y).clamp(0.0, 1.0);
        Anchor {
            edge: Edge::from_normalized(x, y),
            monitor: id,
            x: round3(x),
            y: round3(y),
        }
    }
}

impl Default for Edge {
    fn default() -> Edge {
        Edge::RightBottom
    }
}

/// The monitor whose full bounds contain the point (last match wins, which
/// mirrors Win32's behaviour for the primary covering `(0, 0)`).
pub fn monitor_for_point(mons: &[MonitorInfo], x: i32, y: i32) -> Option<usize> {
    mons.iter().rposition(|m| m.full_bounds().contains(x, y))
}

/// The monitor that contains the rect's centre, then its corners. Used for
/// the authorized target window, whose centre is the best hint when it
/// straddles two monitors.
pub fn monitor_for_rect(mons: &[MonitorInfo], rect: Rect) -> Option<usize> {
    let (cx, cy) = rect.center();
    monitor_for_point(mons, cx, cy)
        .or_else(|| monitor_for_point(mons, rect.x, rect.y))
        .or_else(|| monitor_for_point(mons, rect.right() - 1, rect.bottom() - 1))
}

/// Effective scale of monitor `idx`; non-finite or non-positive values read as
/// 100 % so a bad DPI report cannot produce a zero-sized window.
pub fn scale_at(mons: &[MonitorInfo], idx: usize) -> f64 {
    mons.get(idx).map(|m| sanitize_scale(m.scale)).unwrap_or(1.0)
}

fn sanitize_scale(scale: f64) -> f64 {
    if scale.is_finite() && scale > 0.0 { scale } else { 1.0 }
}

/// DIP → physical pixels on a monitor of `scale`, rounded and at least 1.
fn dip_to_px(dip: f64, scale: f64) -> i32 {
    let dip = if dip.is_finite() { dip } else { 0.0 };
    let px = dip * sanitize_scale(scale);
    px.round().clamp(1.0, i32::MAX as f64) as i32
}

/// A saved normalised position on `work` for a window of `size`, clamped to
/// the work area. Used when the anchor carries a real dragged position rather
/// than only a corner hint.
fn normalized_origin(work: Rect, size: (i32, i32), x: f64, y: f64) -> (i32, i32) {
    let span_x = (work.w.saturating_sub(size.0)).max(0) as f64;
    let span_y = (work.h.saturating_sub(size.1)).max(0) as f64;
    let nx = if x.is_finite() { x.clamp(0.0, 1.0) } else { 0.0 };
    let ny = if y.is_finite() { y.clamp(0.0, 1.0) } else { 1.0 };
    let ox = work.x as f64 + nx * span_x;
    let oy = work.y as f64 + ny * span_y;
    let clamped = clamp_rect(
        Rect::new(
            ox.round().clamp(i32::MIN as f64, i32::MAX as f64) as i32,
            oy.round().clamp(i32::MIN as f64, i32::MAX as f64) as i32,
            size.0,
            size.1,
        ),
        work,
    );
    (clamped.x, clamped.y)
}

/// The saved normalized position, when it carries information beyond the
/// edge's default hint. Corner-only anchors (`Anchor::default`,
/// `Anchor::on_monitor`) keep their historical 16 DIP inset placement; an
/// anchor written by a drag (or the contract's `x`/`y` example) is placed at
/// its saved position.
fn saved_position(anchor: &Anchor) -> Option<(f64, f64)> {
    let (hx, hy) = anchor.edge.normalized_hint();
    if !anchor.x.is_finite() || !anchor.y.is_finite() {
        return None;
    }
    if (anchor.x - hx).abs() <= 1e-6 && (anchor.y - hy).abs() <= 1e-6 {
        None
    } else {
        Some((anchor.x, anchor.y))
    }
}

/// Origin of a window of `size` at `edge`, inset by `inset` from the work
/// area. Not clamped; [`clamp_rect`] does that.
fn corner_origin(work: Rect, size: (i32, i32), inset: i32, edge: Edge) -> (i32, i32) {
    let left = work.x.saturating_add(inset);
    let top = work.y.saturating_add(inset);
    let right = work.right().saturating_sub(inset).saturating_sub(size.0);
    let bottom = work.bottom().saturating_sub(inset).saturating_sub(size.1);
    match edge {
        Edge::RightBottom => (right, bottom),
        Edge::LeftBottom => (left, bottom),
        Edge::LeftTop => (left, top),
        Edge::RightTop => (right, top),
    }
}

/// Move and shrink `r` so it lies fully inside `work`. An empty work area
/// leaves the rect untouched (the caller has no better information).
pub fn clamp_rect(r: Rect, work: Rect) -> Rect {
    if work.w <= 0 || work.h <= 0 {
        return r;
    }
    let w = if r.w < 1 { 1 } else { r.w.min(work.w) };
    let h = if r.h < 1 { 1 } else { r.h.min(work.h) };
    let x = r.x.clamp(work.x, work.right().saturating_sub(w));
    let y = r.y.clamp(work.y, work.bottom().saturating_sub(h));
    Rect::new(x, y, w, h)
}

/// Legal (in-work-area, no protected overlap) placement for the floating UI.
///
/// Monitor choice, in order:
/// 1. `anchor.monitor` when it names a monitor in `mons` (a placement the user
///    already saved wins). A saved id that no longer exists does **not** fall
///    through to the target or the pointer; it goes to `primary_index`
///    (the monitor was unplugged, so the predictable answer is the primary).
/// 2. the monitor of `target` — the caller decides which rect wins, so pass
///    the authorized target rect, or the foreground window rect when that is
///    the best hint;
/// 3. the monitor of `pointer`;
/// 4. `primary_index`.
///
/// The corner starts at `anchor.edge` (default right-bottom) with a 16 DIP
/// inset from the **work** area (taskbar-safe), and moves to the next legal
/// corner clockwise while the candidate overlaps any `protected` rect (the
/// confirm card, a target highlight). The result is always clamped fully
/// inside the work area, including negative-coordinate and left-side monitors.
///
/// Physical size is `size_dip * scale_at(mons, chosen)` only.
pub fn place_floating(
    mons: &[MonitorInfo],
    target: Option<Rect>,
    pointer: Option<(i32, i32)>,
    primary_index: usize,
    size_dip: (f64, f64),
    anchor: &Anchor,
    protected: &[Rect],
) -> Placement {
    if mons.is_empty() {
        return Placement {
            origin: (0, 0),
            monitor_index: 0,
            fallback_corner: None,
        };
    }
    let primary = if primary_index < mons.len() {
        primary_index
    } else {
        mons.iter().position(|m| m.primary).unwrap_or(0)
    };
    let idx = match anchor.monitor.as_deref() {
        Some(id) => mons.iter().position(|m| m.id == id).unwrap_or(primary),
        None => target
            .and_then(|t| monitor_for_rect(mons, t))
            .or_else(|| pointer.and_then(|(x, y)| monitor_for_point(mons, x, y)))
            .unwrap_or(primary),
    };
    let scale = scale_at(mons, idx);
    let size = (dip_to_px(size_dip.0, scale), dip_to_px(size_dip.1, scale));
    let work = mons[idx].work_area();
    let inset = dip_to_px(16.0, scale);

    // A saved dragged position wins over the corner, then is clamped to the
    // (possibly changed DPI / unplugged-and-replaced) monitor's work area.
    if let Some((x, y)) = saved_position(anchor)
        && !work.is_empty()
    {
        let (ox, oy) = normalized_origin(work, size, x, y);
        let rect = clamp_rect(Rect::new(ox, oy, size.0, size.1), work);
        let overlap = protected.iter().map(|p| rect.intersection(p).area()).sum::<i64>();
        if overlap == 0 {
            return Placement {
                origin: (rect.x, rect.y),
                monitor_index: idx,
                fallback_corner: None,
            };
        }
    }

    let mut edge = anchor.edge;
    let mut legal: Option<(Edge, Rect)> = None;
    let mut least_bad: Option<(Edge, Rect, i64)> = None;
    for _ in 0..4 {
        let (cx, cy) = corner_origin(work, size, inset, edge);
        let candidate = clamp_rect(Rect::new(cx, cy, size.0, size.1), work);
        let overlap = protected.iter().map(|p| candidate.intersection(p).area()).sum::<i64>();
        if overlap == 0 {
            legal = Some((edge, candidate));
            break;
        }
        if least_bad.is_none_or(|(_, _, best)| overlap < best) {
            least_bad = Some((edge, candidate, overlap));
        }
        edge = edge.next_clockwise();
    }

    let (used_edge, rect, forced) = match (legal, least_bad) {
        (Some((e, r)), _) => (e, r, false),
        (None, Some((e, r, _))) => (e, r, true),
        (None, None) => (anchor.edge, clamp_rect(Rect::new(0, 0, size.0, size.1), work), true),
    };
    let fallback_corner = if forced || used_edge != anchor.edge {
        Some(used_edge)
    } else {
        None
    };
    Placement {
        origin: (rect.x, rect.y),
        monitor_index: idx,
        fallback_corner,
    }
}

/// Anchor for a window rectangle after a drag or move. Chooses the monitor
/// that contains the rectangle's centre/corners (falling back to the monitor
/// with the largest overlap, then the primary) and stores the normalised
/// origin inside that monitor's work area, clamped to `[0, 1]`.
///
/// This replaces the old save path that fed the window back through
/// `place_floating` with the *previous* anchor (whose saved monitor won) and
/// therefore could never persist a drag to another monitor.
pub fn anchor_from_rect(mons: &[MonitorInfo], rect: Rect) -> Option<Anchor> {
    if mons.is_empty() {
        return None;
    }
    let primary = mons.iter().position(|m| m.primary).unwrap_or(0);
    let idx = monitor_for_rect(mons, rect)
        .or_else(|| {
            mons.iter()
                .enumerate()
                .max_by_key(|(_, m)| m.full_bounds().intersection(&rect).area())
                .and_then(|(i, m)| (m.full_bounds().intersection(&rect).area() > 0).then_some(i))
        })
        .unwrap_or(primary);
    let m = &mons[idx];
    let work = m.work_area();
    if work.is_empty() {
        return Some(Anchor {
            edge: Edge::RightBottom,
            monitor: Some(m.id.clone()),
            ..Anchor::at(Edge::RightBottom)
        });
    }
    let span_x = (work.w.saturating_sub(rect.w)).max(1) as f64;
    let span_y = (work.h.saturating_sub(rect.h)).max(1) as f64;
    let x = ((rect.x - work.x) as f64 / span_x).clamp(0.0, 1.0);
    let y = ((rect.y - work.y) as f64 / span_y).clamp(0.0, 1.0);
    Some(Anchor {
        edge: Edge::from_normalized(x, y),
        monitor: Some(m.id.clone()),
        x: round3(x),
        y: round3(y),
    })
}

/// Full physical bounds of the monitor that should host the overlay.
///
/// Monitor choice:
/// 1. the monitor containing `target` (the authorized target window / the
///    annotation's physical rect), so the overlay follows the real target
///    across monitors including negative coordinates and mixed DPI;
/// 2. `preferred_monitor` when that id exists (the monitor it was last on);
/// 3. the primary monitor.
///
/// The returned rectangle is the monitor's `rcMonitor` (the whole display,
/// taskbar included) in physical pixels. Mixed DPI needs no conversion here
/// because both the overlay and target coordinates are physical.
pub fn overlay_bounds(
    mons: &[MonitorInfo],
    target: Option<Rect>,
    preferred_monitor: Option<&str>,
    primary_index: usize,
) -> Option<(usize, Rect)> {
    if mons.is_empty() {
        return None;
    }
    let primary = if primary_index < mons.len() {
        primary_index
    } else {
        mons.iter().position(|m| m.primary).unwrap_or(0)
    };
    let idx = target
        .and_then(|t| monitor_for_rect(mons, t))
        .or_else(|| preferred_monitor.and_then(|id| mons.iter().position(|m| m.id == id)))
        .unwrap_or(primary);
    let bounds = mons[idx].full_bounds();
    if bounds.is_empty() {
        return None;
    }
    Some((idx, bounds))
}

/// Where the quick panel goes, and its physical size.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct QuickPlacement {
    pub origin: (i32, i32),
    pub size: (i32, i32),
    pub monitor_index: usize,
    pub fallback_corner: Option<Corner>,
}

/// Place the quick panel (contract section 10: 480×280 DIP, clamped to 40 %
/// of the work area height, maximum shell width 560 DIP). The origin follows
/// [`place_floating`] (saved anchor, target monitor, pointer, primary) and is
/// fully clamped inside the chosen monitor's work area.
pub fn place_quick(
    mons: &[MonitorInfo],
    target: Option<Rect>,
    pointer: Option<(i32, i32)>,
    primary_index: usize,
    size_dip: (f64, f64),
    anchor: &Anchor,
    protected: &[Rect],
) -> QuickPlacement {
    if mons.is_empty() {
        return QuickPlacement {
            origin: (0, 0),
            size: (dip_to_px(size_dip.0, 1.0).min(560), dip_to_px(size_dip.1, 1.0)),
            monitor_index: 0,
            fallback_corner: None,
        };
    }
    let primary = if primary_index < mons.len() {
        primary_index
    } else {
        mons.iter().position(|m| m.primary).unwrap_or(0)
    };
    let idx = match anchor.monitor.as_deref() {
        Some(id) => mons.iter().position(|m| m.id == id).unwrap_or(primary),
        None => target
            .and_then(|t| monitor_for_rect(mons, t))
            .or_else(|| pointer.and_then(|(x, y)| monitor_for_point(mons, x, y)))
            .unwrap_or(primary),
    };
    let scale = scale_at(mons, idx);
    let work = mons[idx].work_area();
    let mut w = dip_to_px(size_dip.0, scale).min(dip_to_px(560.0, scale));
    let mut h = dip_to_px(size_dip.1, scale);
    if !work.is_empty() {
        let forty_percent = ((work.h as f64 * 0.40).floor() as i32).max(1);
        h = h.min(forty_percent).min(work.h);
        w = w.min(work.w);
    }
    let adjusted_dip = (w as f64 / scale, h as f64 / scale);
    let placed = place_floating(mons, target, pointer, primary, adjusted_dip, anchor, protected);
    // Recompute the exact clamped physical rect on the chosen monitor.
    let chosen_work = mons[placed.monitor_index].work_area();
    let rect = if chosen_work.is_empty() {
        Rect::new(placed.origin.0, placed.origin.1, w, h)
    } else {
        clamp_rect(Rect::new(placed.origin.0, placed.origin.1, w, h), chosen_work)
    };
    QuickPlacement {
        origin: (rect.x, rect.y),
        size: (rect.w.max(1), rect.h.max(1)),
        monitor_index: placed.monitor_index,
        fallback_corner: placed.fallback_corner,
    }
}

/// Placement of the confirmation card: horizontally centred, near the top of
/// the chosen monitor's work area, clamped fully inside it.
///
/// `monitor_index` is clamped to the slice; an empty slice returns `(0, 0)`.
pub fn place_confirm(
    mons: &[MonitorInfo],
    monitor_index: usize,
    card_size_dip: (f64, f64),
    top_inset_dip: f64,
) -> (i32, i32) {
    let Some(m) = mons.get(monitor_index).or_else(|| mons.first()) else {
        return (0, 0);
    };
    let scale = sanitize_scale(m.scale);
    let w = dip_to_px(card_size_dip.0, scale);
    let h = dip_to_px(card_size_dip.1, scale);
    let work = m.work_area();
    if work.is_empty() {
        return (0, 0);
    }
    let x = work.x.saturating_add((work.w - w).div_euclid(2));
    let y = work.y.saturating_add(dip_to_px(top_inset_dip.max(0.0), scale));
    let r = clamp_rect(Rect::new(x, y, w, h), work);
    (r.x, r.y)
}

fn round3(v: f64) -> f64 {
    (v * 1000.0).round() / 1000.0
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mon(id: &str, x: i32, y: i32, w: i32, h: i32, work: Rect, scale: f64, primary: bool) -> MonitorInfo {
        MonitorInfo::new(id, Rect::new(x, y, w, h), work, scale, primary)
    }

    /// 1920×1080 at 100 %, taskbar 48 px at the bottom.
    fn primary_1080() -> MonitorInfo {
        mon("primary", 0, 0, 1920, 1080, Rect::new(0, 0, 1920, 1032), 1.0, true)
    }

    fn primary_1080_auto_hide() -> MonitorInfo {
        mon("primary", 0, 0, 1920, 1080, Rect::new(0, 0, 1920, 1080), 1.0, true)
    }

    #[test]
    fn primary_1920x1080_default_corner() {
        let mons = [primary_1080_auto_hide()];
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &Anchor::default(), &[]);
        // 1920 - 16 - 320, 1080 - 16 - 52
        assert_eq!(p.origin, (1584, 1012));
        assert_eq!(p.monitor_index, 0);
        assert_eq!(p.fallback_corner, None);
    }

    #[test]
    fn taskbar_excludes_bottom_48px() {
        let mons = [primary_1080()];
        let taskbar = place_floating(&mons, None, None, 0, (320.0, 52.0), &Anchor::default(), &[]);
        // Work area is 1032 high, so the window sits above the taskbar.
        assert_eq!(taskbar.origin, (1584, 964));
        let r = taskbar.rect((320, 52));
        assert_eq!(r.bottom(), 1016);
        assert!(r.bottom() <= 1032);
    }

    #[test]
    fn auto_hide_taskbar_work_equals_bounds() {
        let mons = [primary_1080_auto_hide()];
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &Anchor::default(), &[]);
        assert_eq!(p.origin, (1584, 1012));
        assert_eq!(p.rect((320, 52)).bottom(), 1064);
    }

    #[test]
    fn left_secondary_at_150_percent_uses_its_own_scale() {
        // Secondary to the LEFT of the primary: x in -1920..0.
        let mons = [
            primary_1080_auto_hide(),
            mon(
                "left",
                -1920,
                0,
                1920,
                1080,
                Rect::new(-1920, 0, 1920, 1080),
                1.5,
                false,
            ),
        ];
        let target = Rect::new(-1000, 400, 200, 100);
        let p = place_floating(&mons, Some(target), None, 0, (320.0, 52.0), &Anchor::default(), &[]);
        assert_eq!(p.monitor_index, 1);
        // 320*1.5 = 480, 52*1.5 = 78, inset 16*1.5 = 24.
        // x = -1920 + 1920 - 24 - 480 = -504; y = 1080 - 24 - 78 = 978.
        assert_eq!(p.origin, (-504, 978));
        let r = p.rect((480, 78));
        assert!(r.x >= -1920 && r.right() <= 0);
        assert!(r.y >= 0 && r.bottom() <= 1080);
    }

    #[test]
    fn mixed_dpi_primary_100_and_secondary_150() {
        // Secondary to the RIGHT of the primary at 150 %.
        let mons = [
            primary_1080_auto_hide(),
            mon("right", 1920, 0, 2560, 1440, Rect::new(1920, 0, 2560, 1440), 1.5, false),
        ];
        // Target on the primary: primary scale must win (52 px high, not 78).
        let p1 = place_floating(
            &mons,
            Some(Rect::new(100, 100, 50, 50)),
            None,
            0,
            (320.0, 52.0),
            &Anchor::default(),
            &[],
        );
        assert_eq!(p1.monitor_index, 0);
        assert_eq!(p1.origin, (1584, 1012));
        // Target on the secondary: that monitor's 150 % must win.
        let p2 = place_floating(
            &mons,
            Some(Rect::new(2000, 100, 50, 50)),
            None,
            0,
            (320.0, 52.0),
            &Anchor::default(),
            &[],
        );
        assert_eq!(p2.monitor_index, 1);
        // 1920 + 2560 - 24 - 480, 1440 - 24 - 78
        assert_eq!(p2.origin, (3976, 1338));
        assert_eq!(p2.rect((480, 78)).right(), 4456);
    }

    #[test]
    fn protected_rect_moves_to_next_corner_clockwise() {
        let mons = [primary_1080_auto_hide()];
        // The confirm card sits exactly where the right-bottom default would go.
        let protected = [Rect::new(1500, 980, 420, 100)];
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &Anchor::default(), &protected);
        // Right-bottom is blocked; next clockwise is left-bottom at 16 DIP.
        assert_eq!(p.fallback_corner, Some(Edge::LeftBottom));
        assert_eq!(p.origin, (16, 1012));
        assert!(!p.rect((320, 52)).intersects(&protected[0]));
    }

    #[test]
    fn protected_rects_walk_clockwise_until_a_legal_corner() {
        let mons = [primary_1080_auto_hide()];
        let protected = [
            Rect::new(1500, 980, 420, 100), // blocks right-bottom
            Rect::new(0, 980, 420, 100),    // blocks left-bottom
            Rect::new(0, 0, 420, 100),      // blocks left-top
        ];
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &Anchor::default(), &protected);
        assert_eq!(p.fallback_corner, Some(Edge::RightTop));
        assert_eq!(p.origin, (1584, 16));
    }

    #[test]
    fn all_corners_protected_picks_least_overlap() {
        let mons = [primary_1080_auto_hide()];
        // Everything except a 40 px strip on the right is covered.
        let protected = [Rect::new(0, 0, 1600, 1080)];
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &Anchor::default(), &protected);
        // Right-bottom/right-top stay over x 1584..1904, overlap 16*52 for
        // right-bottom; left corners overlap fully. Least bad is a right corner.
        assert!(p.fallback_corner.is_some());
        assert!(p.origin.0 >= 1584);
    }

    #[test]
    fn unknown_saved_monitor_falls_back_to_primary_and_clamps() {
        let mons = [
            primary_1080_auto_hide(),
            mon(
                "left",
                -1920,
                0,
                1920,
                1080,
                Rect::new(-1920, 0, 1920, 1080),
                1.5,
                false,
            ),
        ];
        // Saved on a monitor that is gone; pointer is on the secondary, but a
        // saved anchor whose monitor vanished goes to the primary.
        let anchor = Anchor {
            monitor: Some("unplugged".into()),
            ..Anchor::default()
        };
        let p = place_floating(&mons, None, Some((-1000, 500)), 0, (320.0, 52.0), &anchor, &[]);
        assert_eq!(p.monitor_index, 0);
        assert_eq!(p.origin, (1584, 1012));
        let r = p.rect((320, 52));
        assert!(r.x >= 0 && r.right() <= 1920 && r.y >= 0 && r.bottom() <= 1080);
    }

    #[test]
    fn unknown_saved_monitor_clamps_when_primary_is_small() {
        // A 800×600 work area with a 320×52 window placed right-bottom is fine,
        // but a saved x/y would not help; assert the clamp keeps it inside.
        let mons = [mon("tiny", 0, 0, 800, 560, Rect::new(0, 0, 800, 560), 1.0, true)];
        let anchor = Anchor {
            monitor: Some("gone".into()),
            ..Anchor::default()
        };
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &anchor, &[]);
        assert_eq!(p.origin, (464, 492));
        assert_eq!(p.monitor_index, 0);
    }

    #[test]
    fn saved_anchor_monitor_wins_over_target() {
        let mons = [
            primary_1080_auto_hide(),
            mon(
                "left",
                -1920,
                0,
                1920,
                1080,
                Rect::new(-1920, 0, 1920, 1080),
                1.0,
                false,
            ),
        ];
        let anchor = Anchor::on_monitor(Edge::LeftTop, "left");
        let p = place_floating(
            &mons,
            Some(Rect::new(100, 100, 20, 20)),
            None,
            0,
            (320.0, 52.0),
            &anchor,
            &[],
        );
        assert_eq!(p.monitor_index, 1);
        assert_eq!(p.origin, (-1904, 16));
        assert_eq!(p.fallback_corner, None);
    }

    #[test]
    fn pointer_outside_all_monitors_falls_back_to_primary() {
        let mons = [
            primary_1080_auto_hide(),
            mon(
                "left",
                -1920,
                0,
                1920,
                1080,
                Rect::new(-1920, 0, 1920, 1080),
                1.5,
                false,
            ),
        ];
        let p = place_floating(
            &mons,
            None,
            Some((9000, 9000)),
            0,
            (320.0, 52.0),
            &Anchor::default(),
            &[],
        );
        assert_eq!(p.monitor_index, 0);
        assert_eq!(p.origin, (1584, 1012));
    }

    #[test]
    fn pointer_negative_coordinates_land_on_left_monitor() {
        let mons = [
            primary_1080_auto_hide(),
            mon(
                "left",
                -1920,
                0,
                1920,
                1080,
                Rect::new(-1920, 0, 1920, 1080),
                1.5,
                false,
            ),
        ];
        let p = place_floating(&mons, None, Some((-5, 540)), 0, (320.0, 52.0), &Anchor::default(), &[]);
        assert_eq!(p.monitor_index, 1);
        assert_eq!(p.origin, (-504, 978));
    }

    #[test]
    fn size_larger_than_work_area_is_clamped() {
        let mons = [mon("small", 0, 0, 800, 600, Rect::new(0, 0, 800, 600), 1.0, true)];
        let p = place_floating(&mons, None, None, 0, (1000.0, 800.0), &Anchor::default(), &[]);
        assert_eq!(p.origin, (0, 0));
        assert_eq!(p.rect((800, 600)).right(), 800);
        assert_eq!(p.rect((800, 600)).bottom(), 600);
    }

    #[test]
    fn clamp_rect_on_negative_monitor() {
        let work = Rect::new(-1920, 0, 1920, 1080);
        let r = clamp_rect(Rect::new(-2500, -50, 480, 78), work);
        assert_eq!(r, Rect::new(-1920, 0, 480, 78));
        // Wider than the work area: shrink to the work area, not overflow.
        let wide = clamp_rect(Rect::new(-2500, 100, 4000, 78), work);
        assert_eq!(wide, Rect::new(-1920, 100, 1920, 78));
    }

    #[test]
    fn monitor_for_point_accepts_bounds_beyond_work_area() {
        // Work area excludes the taskbar; a point on the taskbar is still
        // on the monitor, so it must resolve to that monitor.
        let mons = [primary_1080()];
        assert_eq!(monitor_for_point(&mons, 500, 1050), Some(0));
        assert_eq!(monitor_for_point(&mons, 500, 1100), None);
        assert_eq!(monitor_for_point(&mons, 1920, 10), None);
    }

    #[test]
    fn bounds_defaulting_to_work_area() {
        let m = MonitorInfo {
            bounds: Rect::default(),
            ..primary_1080()
        };
        assert_eq!(m.full_bounds(), Rect::new(0, 0, 1920, 1032));
        let m2 = MonitorInfo {
            work: Rect::default(),
            ..primary_1080()
        };
        assert_eq!(m2.work_area(), Rect::new(0, 0, 1920, 1080));
    }

    #[test]
    fn confirm_card_centred_near_top_on_each_monitor() {
        let mons = [
            primary_1080(),
            mon(
                "left",
                -1920,
                0,
                1920,
                1080,
                Rect::new(-1920, 0, 1920, 1080),
                1.5,
                false,
            ),
        ];
        // 480×176 DIP at 100 %, 72 DIP from the top of the work area.
        let p0 = place_confirm(&mons, 0, (480.0, 176.0), 72.0);
        assert_eq!(p0, ((1920 - 480) / 2, 72));
        // 150 %: 720×264, x = -1920 + (1920-720)/2 = -1320, y = 108.
        let p1 = place_confirm(&mons, 1, (480.0, 176.0), 72.0);
        assert_eq!(p1, (-1320, 108));
        // Clamped: a 200 px work area cannot hold the 264 px card, so the
        // origin is pushed back to the top-left of the work area.
        let tiny = [mon("tiny", 0, 0, 600, 200, Rect::new(0, 0, 600, 200), 1.5, true)];
        let p2 = place_confirm(&tiny, 0, (480.0, 176.0), 72.0);
        assert_eq!(p2, (0, 0));
        assert_eq!(place_confirm(&[], 0, (480.0, 176.0), 72.0), (0, 0));
        // Out-of-range index uses the first monitor, not a panic.
        assert_eq!(place_confirm(&mons, 9, (480.0, 176.0), 72.0), p0);
    }

    #[test]
    fn to_anchor_round_trips_the_corner() {
        let mons = [primary_1080_auto_hide()];
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &Anchor::default(), &[]);
        let a = p.to_anchor(&mons, (320, 52));
        assert_eq!(a.edge, Edge::RightBottom);
        assert_eq!(a.monitor.as_deref(), Some("primary"));
        assert!((a.x - 0.99).abs() < 0.002); // 1584 / 1600
        assert!((a.y - 0.984).abs() < 0.002); // 1012 / 1028
        // Placing with the produced anchor (no monitor preference issue) keeps
        // the same corner and origin.
        let p2 = place_floating(&mons, None, None, 0, (320.0, 52.0), &a, &[]);
        assert_eq!(p2.origin, p.origin);
    }

    #[test]
    fn anchor_serde_defaults_and_settings_strings() {
        let a: Anchor = serde_json::from_str(r#"{"edge":"left-top","monitor":"m1","x":0.1,"y":0.2}"#).unwrap();
        assert_eq!(
            a,
            Anchor {
                edge: Edge::LeftTop,
                monitor: Some("m1".into()),
                x: 0.1,
                y: 0.2
            }
        );
        let empty: Anchor = serde_json::from_str("{}").unwrap();
        assert_eq!(empty, Anchor::default());
        let partial: Anchor = serde_json::from_str(r#"{"monitor":"m2"}"#).unwrap();
        assert_eq!(partial.edge, Edge::RightBottom);
        assert_eq!(partial.x, 0.98);
        assert_eq!(partial.y, 0.98);
        // The contract's settings default string survives a round trip.
        let contract: Anchor =
            serde_json::from_str(r#"{"edge":"right-bottom","monitor":null,"x":0.9,"y":0.75}"#).unwrap();
        assert_eq!(contract.edge, Edge::RightBottom);
        assert_eq!(serde_json::to_string(&Edge::RightTop).unwrap(), "\"right-top\"");
    }

    #[test]
    fn next_clockwise_covers_all_four() {
        let mut e = Edge::RightBottom;
        for expected in [Edge::LeftBottom, Edge::LeftTop, Edge::RightTop, Edge::RightBottom] {
            e = e.next_clockwise();
            assert_eq!(e, expected);
        }
        assert_eq!(Edge::ALL.len(), 4);
    }

    #[test]
    fn saved_normalized_anchor_is_used_and_clamped() {
        let mons = [primary_1080()];
        // A saved drag position (x/y beyond the edge's default hint) wins.
        let saved = Anchor {
            edge: Edge::LeftTop,
            monitor: Some("primary".into()),
            x: 0.5,
            y: 0.25,
        };
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &saved, &[]);
        // work 1920x1032; span 1600x980 -> (800, 245).
        assert_eq!(p.origin, (800, 245));
        assert_eq!(p.fallback_corner, None);

        // Corrupt/out-of-range saved values clamp inside the work area.
        let wild = Anchor {
            edge: Edge::LeftTop,
            monitor: Some("primary".into()),
            x: 7.5,
            y: -3.0,
        };
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &wild, &[]);
        // x clamps to 1.0 (right edge), y clamps to 0.0 (top edge).
        assert_eq!(p.origin, (1600, 0));
        let r = p.rect((320, 52));
        assert!(r.x >= 0 && r.right() <= 1920 && r.y >= 0 && r.bottom() <= 1032);
    }

    #[test]
    fn saved_anchor_recomputes_after_dpi_change() {
        // Same normalized position on a 150 % monitor: physical size grows,
        // the origin is recomputed from the new work span and stays inside.
        let work = Rect::new(0, 0, 2880, 1620);
        let mons = [mon("primary", 0, 0, 2880, 1620, work, 1.5, true)];
        let saved = Anchor {
            edge: Edge::RightBottom,
            monitor: Some("primary".into()),
            x: 0.25,
            y: 0.5,
        };
        let p = place_floating(&mons, None, None, 0, (320.0, 52.0), &saved, &[]);
        // size 480x78; span 2400x1542; x=600, y=771.
        assert_eq!(p.origin, (600, 771));
        let r = p.rect((480, 78));
        assert!(r.x >= 0 && r.right() <= 2880 && r.y >= 0 && r.bottom() <= 1620);
    }

    #[test]
    fn dragged_window_saves_the_monitor_it_landed_on() {
        let mons = [
            primary_1080_auto_hide(),
            mon("right", 1920, 0, 2560, 1440, Rect::new(1920, 0, 2560, 1440), 1.5, false),
        ];
        // On the 150 % monitor the capsule is 480x78 physical.
        let rect = Rect::new(2500, 100, 480, 78);
        let a = anchor_from_rect(&mons, rect).expect("anchor");
        assert_eq!(a.monitor.as_deref(), Some("right"));
        let placed = place_floating(&mons, None, None, 0, (320.0, 52.0), &a, &[]);
        assert_eq!(placed.monitor_index, 1);
        let got = placed.rect((480, 78));
        assert!((got.x - rect.x).abs() <= 1, "x {} vs {}", got.x, rect.x);
        assert!((got.y - rect.y).abs() <= 1, "y {} vs {}", got.y, rect.y);
    }

    #[test]
    fn dragged_window_on_negative_monitor_round_trips() {
        let mons = [
            primary_1080_auto_hide(),
            mon(
                "left",
                -1920,
                0,
                1920,
                1080,
                Rect::new(-1920, 0, 1920, 1032),
                1.5,
                false,
            ),
        ];
        let rect = Rect::new(-1500, 400, 480, 78);
        let a = anchor_from_rect(&mons, rect).expect("anchor");
        assert_eq!(a.monitor.as_deref(), Some("left"));
        let placed = place_floating(&mons, None, None, 0, (320.0, 52.0), &a, &[]);
        assert_eq!(placed.monitor_index, 1);
        let got = placed.rect((480, 78));
        assert!((got.x - rect.x).abs() <= 1);
        assert!((got.y - rect.y).abs() <= 1);
        assert!(got.x >= -1920 && got.right() <= 0);
    }

    #[test]
    fn overlay_follows_the_authorized_target_monitor() {
        let mons = [
            primary_1080(),
            mon(
                "left",
                -1920,
                0,
                1920,
                1080,
                Rect::new(-1920, 0, 1920, 1080),
                1.5,
                false,
            ),
            mon("right", 1920, 0, 2560, 1440, Rect::new(1920, 0, 2560, 1440), 1.25, false),
        ];
        let target = Rect::new(-1000, 400, 200, 100);
        let (idx, bounds) = overlay_bounds(&mons, Some(target), None, 0).unwrap();
        assert_eq!(idx, 1);
        assert_eq!(bounds, Rect::new(-1920, 0, 1920, 1080));
        // Physical bounds are the monitor's own: mixed DPI needs no scaling.
        let target_right = Rect::new(2500, 100, 200, 100);
        let (idx, bounds) = overlay_bounds(&mons, Some(target_right), None, 0).unwrap();
        assert_eq!(idx, 2);
        assert_eq!(bounds, Rect::new(1920, 0, 2560, 1440));
        // No target: preferred id (last monitor), then unplugged -> primary.
        assert_eq!(overlay_bounds(&mons, None, Some("left"), 0).unwrap().0, 1);
        assert_eq!(overlay_bounds(&mons, None, Some("gone"), 0).unwrap().0, 0);
        assert!(overlay_bounds(&[], Some(target), None, 0).is_none());
    }

    #[test]
    fn quick_panel_clamps_to_forty_percent_height_and_max_width() {
        // 800x600 work area at 100 %: 280 DIP -> capped at 240 (40 %).
        let mons = [mon("small", 0, 0, 800, 600, Rect::new(0, 0, 800, 600), 1.0, true)];
        let q = place_quick(&mons, None, None, 0, (480.0, 280.0), &Anchor::default(), &[]);
        assert_eq!(q.size, (480, 240));
        let r = Rect::new(q.origin.0, q.origin.1, q.size.0, q.size.1);
        assert!(r.x >= 0 && r.right() <= 800 && r.y >= 0 && r.bottom() <= 600);

        // 150 % monitor: 480x280 DIP -> 720x420 physical, 40 % of 900 = 360.
        let scaled = [mon(
            "hi",
            0,
            0,
            2880,
            1620,
            Rect::new(0, 0, 2880, 900),
            1.5,
            true,
        )];
        let q = place_quick(&scaled, None, None, 0, (480.0, 280.0), &Anchor::default(), &[]);
        assert_eq!(q.size, (720, 360));
        // Wider than the 560 DIP shell maximum is clamped to 560 DIP.
        let q = place_quick(&scaled, None, None, 0, (900.0, 280.0), &Anchor::default(), &[]);
        assert_eq!(q.size.0, 840); // 560 * 1.5
    }

    #[test]
    fn quick_panel_on_negative_monitor_stays_in_bounds() {
        let mons = [
            primary_1080_auto_hide(),
            mon(
                "left",
                -1920,
                0,
                1920,
                1080,
                Rect::new(-1920, 0, 1920, 1080),
                1.0,
                false,
            ),
        ];
        let anchor = Anchor::on_monitor(Edge::LeftBottom, "left");
        let q = place_quick(&mons, None, None, 0, (480.0, 280.0), &anchor, &[]);
        assert_eq!(q.monitor_index, 1);
        let r = Rect::new(q.origin.0, q.origin.1, q.size.0, q.size.1);
        assert!(r.x >= -1920 && r.right() <= 0);
        assert!(r.y >= 0 && r.bottom() <= 1080);
    }
}
