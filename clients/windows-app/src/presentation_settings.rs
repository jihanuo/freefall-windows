//! The presentation slice of the settings file (contract section 8).
//!
//! `Settings` owns the product knobs and reads `%APPDATA%`; the floating UI
//! must not. This module is a typed view of the seven presentation keys only,
//! built from a `serde_json::Value` that `main.rs` already loaded. Keeping it
//! separate means `interaction.rs` tests never touch the file system and a
//! WebView can never reach the real settings structure.
//!
//! Every field carries a default and unknown keys are ignored, so an older
//! settings file loads (T09). Unknown *values* fall back to the default too:
//! a settings file written by a newer build must not blank the surface.

use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::Value;

/// `hidden` or `icon`: what the floating shell shows when nothing is going on.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum IdleVisibility {
    #[default]
    Hidden,
    Icon,
    /// Any value this build does not know collapses to the safe default.
    #[serde(other)]
    Unknown,
}

impl IdleVisibility {
    pub fn as_str(self) -> &'static str {
        match self {
            IdleVisibility::Icon => "icon",
            IdleVisibility::Unknown | IdleVisibility::Hidden => "hidden",
        }
    }
}

/// `system`, `light` or `dark`; handed to the WebViews as a body class.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Theme {
    #[default]
    System,
    Light,
    Dark,
    #[serde(other)]
    Unknown,
}

impl Theme {
    pub fn as_str(self) -> &'static str {
        match self {
            Theme::Light => "light",
            Theme::Dark => "dark",
            Theme::Unknown | Theme::System => "system",
        }
    }
}

/// The saved placement of the floating shell: which screen edge it hugs and
/// where on that edge, as fractions of the work area (0..1).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct Anchor {
    /// `right-bottom`, `left-top`, ... A free string because UI-C owns the
    /// vocabulary and a future edge must not fail to load.
    pub edge: String,
    /// `null` means the monitor the shell was last on.
    pub monitor: Option<String>,
    pub x: f64,
    pub y: f64,
}

impl Default for Anchor {
    fn default() -> Self {
        Anchor {
            edge: "right-bottom".into(),
            monitor: None,
            x: 0.9,
            y: 0.75,
        }
    }
}

impl Anchor {
    /// Read an anchor from a JSON object, field by field. A partial or
    /// mistyped anchor keeps its defaults for the fields it does not carry,
    /// and out-of-range fractions are clamped: a saved 3.0 must not place the
    /// window off screen.
    pub fn from_json(v: &Value) -> Anchor {
        let d = Anchor::default();
        let edge = pick(v, "edge", d.edge.clone());
        let edge = edge.trim().to_ascii_lowercase();
        Anchor {
            edge: if edge.is_empty() { d.edge } else { edge },
            monitor: pick(v, "monitor", d.monitor),
            x: pick(v, "x", d.x).clamp(0.0, 1.0),
            y: pick(v, "y", d.y).clamp(0.0, 1.0),
        }
    }
}

/// The typed view of the presentation keys (`section 8`).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct PresentationSettings {
    /// `hidden` or `icon` when idle.
    pub idle_visibility: IdleVisibility,
    /// Start hidden once onboarding is done.
    pub start_in_background: bool,
    /// Saved placement (owned by UI-C).
    pub floating_anchor: Anchor,
    /// Show annotations while the screen is shared. Never changes capture.
    pub show_screen_feedback: bool,
    /// The three second result timer.
    pub auto_hide_result: bool,
    /// Passed to the WebViews.
    pub theme: Theme,
    /// No pulses or fades.
    pub reduced_motion: bool,
}

impl Default for PresentationSettings {
    fn default() -> Self {
        PresentationSettings {
            idle_visibility: IdleVisibility::Hidden,
            start_in_background: true,
            floating_anchor: Anchor::default(),
            show_screen_feedback: true,
            auto_hide_result: true,
            theme: Theme::System,
            reduced_motion: false,
        }
    }
}

impl PresentationSettings {
    /// Read the presentation keys out of a whole settings object.
    ///
    /// Each key is read on its own so one bad value (or one written by a
    /// newer build) does not discard the rest; unknown keys are ignored at
    /// every level. Never reads the file: the caller owns loading.
    pub fn from_json(v: &Value) -> PresentationSettings {
        let d = PresentationSettings::default();
        // The `Unknown` catch-alls exist only to tolerate a value from a newer
        // build; callers always see a real value.
        let idle_visibility = match pick(v, "idle_visibility", d.idle_visibility) {
            IdleVisibility::Unknown => IdleVisibility::Hidden,
            other => other,
        };
        let theme = match pick(v, "theme", d.theme) {
            Theme::Unknown => Theme::System,
            other => other,
        };
        PresentationSettings {
            idle_visibility,
            start_in_background: pick(v, "start_in_background", d.start_in_background),
            floating_anchor: v
                .get("floating_anchor")
                .map(|a| if a.is_object() { Anchor::from_json(a) } else { d.floating_anchor.clone() })
                .unwrap_or_else(|| d.floating_anchor.clone()),
            show_screen_feedback: pick(v, "show_screen_feedback", d.show_screen_feedback),
            auto_hide_result: pick(v, "auto_hide_result", d.auto_hide_result),
            theme,
            reduced_motion: pick(v, "reduced_motion", d.reduced_motion),
        }
    }
}

/// One field of a JSON object, or `default` when the key is missing, null or
/// of the wrong shape.
fn pick<T: DeserializeOwned>(v: &Value, key: &str, default: T) -> T {
    v.get(key)
        .and_then(|x| serde_json::from_value(x.clone()).ok())
        .unwrap_or(default)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn defaults_match_the_contract() {
        let s = PresentationSettings::default();
        assert_eq!(s.idle_visibility, IdleVisibility::Hidden);
        assert!(s.start_in_background);
        assert_eq!(s.floating_anchor.edge, "right-bottom");
        assert_eq!(s.floating_anchor.monitor, None);
        assert!((s.floating_anchor.x - 0.9).abs() < f64::EPSILON);
        assert!((s.floating_anchor.y - 0.75).abs() < f64::EPSILON);
        assert!(s.show_screen_feedback);
        assert!(s.auto_hide_result);
        assert_eq!(s.theme, Theme::System);
        assert!(!s.reduced_motion);
    }

    /// T09: a settings file from an older build has none of these keys, and a
    /// newer one has keys we do not know. Both load, and the known keys win.
    #[test]
    fn old_and_partial_files_load() {
        let old = json!({
            "provider": "demo", "model": "demo", "mode": "dry-run",
            "hotkey": "ctrl+alt+space", "onboarded": true,
        });
        assert_eq!(PresentationSettings::from_json(&old), PresentationSettings::default());

        let partial = json!({"idle_visibility": "icon"});
        let s = PresentationSettings::from_json(&partial);
        assert_eq!(s.idle_visibility, IdleVisibility::Icon);
        assert!(s.auto_hide_result, "the untouched keys keep their defaults");

        let future = json!({
            "idle_visibility": "icon", "theme": "neon", "future_key": [1, 2],
            "floating_anchor": {"edge": "left-top", "x": 4.0},
        });
        let s = PresentationSettings::from_json(&future);
        assert_eq!(s.idle_visibility, IdleVisibility::Icon);
        assert_eq!(s.theme, Theme::System, "an unknown theme falls back to system");
        assert_eq!(s.floating_anchor.edge, "left-top");
        assert!((s.floating_anchor.x - 1.0).abs() < f64::EPSILON, "clamped");
        assert!((s.floating_anchor.y - 0.75).abs() < f64::EPSILON, "default kept");
    }

    #[test]
    fn a_mistyped_key_does_not_discard_the_others() {
        let v = json!({"idle_visibility": 7, "reduced_motion": true, "auto_hide_result": "no"});
        let s = PresentationSettings::from_json(&v);
        assert_eq!(s.idle_visibility, IdleVisibility::Hidden);
        assert!(s.reduced_motion);
        assert!(s.auto_hide_result);
    }

    #[test]
    fn a_whole_settings_object_round_trips() {
        let s = PresentationSettings {
            idle_visibility: IdleVisibility::Icon,
            auto_hide_result: false,
            theme: Theme::Dark,
            reduced_motion: true,
            floating_anchor: Anchor {
                edge: "left-bottom".into(),
                monitor: Some("DISPLAY2".into()),
                x: 0.1,
                y: 0.8,
            },
            ..PresentationSettings::default()
        };
        let v = serde_json::to_value(&s).unwrap();
        assert_eq!(PresentationSettings::from_json(&v), s);
    }
}
