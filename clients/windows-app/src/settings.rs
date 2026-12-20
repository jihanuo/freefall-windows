//! App settings, the provider catalog and API keys.
//!
//! Non-secret settings live in `%APPDATA%\Freefall\settings.json`; API keys
//! live in the Windows Credential Manager (never in a file) and are handed
//! only to the brain child process this app starts, as environment variables.

use std::path::PathBuf;

use serde::{Deserialize, Serialize};

pub struct ProviderDef {
    /// Stable id stored in settings.json.
    pub id: &'static str,
    /// Shown in the UI.
    pub name: &'static str,
    /// Brain spec prefix (`vendor:model`).
    pub vendor: &'static str,
    /// Environment variable the brain reads the key from, if the provider needs one.
    pub key_env: Option<&'static str>,
    pub default_model: &'static str,
    pub key_hint: &'static str,
    /// A scripted, offline model: dry-run / guide only.
    pub scripted: bool,
}

/// Mirrors the macOS app's provider list (`app/Sources/FreefallCore/BrainLaunch.swift`).
pub const PROVIDERS: &[ProviderDef] = &[
    ProviderDef {
        id: "openrouter",
        name: "OpenRouter",
        vendor: "openrouter",
        key_env: Some("OPENROUTER_API_KEY"),
        default_model: "anthropic/claude-haiku-5.5",
        key_hint: "One key for many models: openrouter.ai/keys",
        scripted: false,
    },
    ProviderDef {
        id: "openai",
        name: "OpenAI",
        vendor: "openai",
        key_env: Some("OPENAI_API_KEY"),
        default_model: "gpt-6-luna",
        key_hint: "platform.openai.com/api-keys",
        scripted: false,
    },
    ProviderDef {
        id: "anthropic",
        name: "Anthropic",
        vendor: "anthropic",
        key_env: Some("ANTHROPIC_API_KEY"),
        default_model: "claude-haiku-5-5",
        key_hint: "console.anthropic.com/settings/keys",
        scripted: false,
    },
    ProviderDef {
        id: "gemini",
        name: "Gemini",
        vendor: "gemini",
        key_env: Some("GEMINI_API_KEY"),
        default_model: "gemini-3.1-flash-lite",
        key_hint: "aistudio.google.com/apikey",
        scripted: false,
    },
    ProviderDef {
        id: "deepseek",
        name: "DeepSeek",
        vendor: "deepseek",
        key_env: Some("DEEPSEEK_API_KEY"),
        default_model: "deepseek-flash",
        key_hint: "platform.deepseek.com/api_keys",
        scripted: false,
    },
    ProviderDef {
        id: "ollama",
        name: "Local (Ollama)",
        vendor: "ollama",
        key_env: None,
        default_model: "qwen3-vl:4b-instruct",
        key_hint: "Runs on this PC with Ollama, no key needed",
        scripted: false,
    },
    ProviderDef {
        id: "demo",
        name: "Demo",
        vendor: "fake",
        key_env: None,
        default_model: "demo",
        key_hint: "A scripted model for a first look: no key, no network",
        scripted: true,
    },
];

/// API-key environment variables the app can keep in the Credential Manager.
pub const KEY_ACCOUNTS: [&str; 6] = [
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
    "DEEPSEEK_API_KEY",
    "DEEPGRAM_API_KEY",
];

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(default)]
pub struct Settings {
    /// Provider id from [`PROVIDERS`].
    pub provider: String,
    /// Model name for the provider (without the `vendor:` prefix).
    pub model: String,
    /// Speech-to-text spec for push to talk: "off", "openai:gpt-4o-mini-transcribe", ...
    pub stt: String,
    /// ISO 639-1 code, "" detects automatically.
    pub stt_language: String,
    /// "dry-run", "background", "drive" or "guide".
    pub mode: String,
    /// "" = full screen; otherwise an executable stem such as "notepad".
    pub private_app: String,
    /// The user enabled Drive mode (moves the real pointer and keyboard).
    pub drive_consent: bool,
    /// Let the planner draw on screen (overlay).
    pub draw: bool,
    /// Speak `say` lines / Live replies (TTS).
    pub voice_replies: bool,
    /// Let the model speak during Live.
    pub live_speak: bool,
    /// Start Freefall when you sign in to Windows.
    pub launch_at_login: bool,
    /// The first-run setup was completed.
    pub onboarded: bool,
    /// Push-to-talk shortcut: "ctrl+alt+space", "ctrl+shift+space", "alt+shift+space", "f9"...
    pub hotkey: String,
    /// Keep the main window on top of other windows.
    pub always_on_top: bool,
    /// V1.2 desktop interaction (contract section 8). Written by the Manager
    /// and read by the floating shell; `#[serde(default)]` above keeps an
    /// older settings file loadable.
    /// "hidden" or "icon": what the spare desktop shows when nothing runs.
    pub idle_visibility: String,
    /// Hide the Manager on start once onboarding is done.
    pub start_in_background: bool,
    /// Saved floating-shell placement (edge, monitor, normalised position).
    pub floating_anchor: crate::placement::Anchor,
    /// Draw the on-screen highlights. Never changes capture permission.
    pub show_screen_feedback: bool,
    /// Retract the capsule three seconds after a successful result.
    pub auto_hide_result: bool,
    /// "system", "light" or "dark", handed to the WebViews.
    pub theme: String,
    /// Skip the non-essential pulses and fades.
    pub reduced_motion: bool,
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            provider: "demo".into(),
            model: "demo".into(),
            stt: "off".into(),
            stt_language: String::new(),
            mode: "dry-run".into(),
            private_app: String::new(),
            drive_consent: false,
            draw: true,
            voice_replies: true,
            live_speak: true,
            launch_at_login: false,
            onboarded: false,
            hotkey: "ctrl+alt+space".into(),
            always_on_top: false,
            idle_visibility: "hidden".into(),
            start_in_background: true,
            floating_anchor: crate::placement::Anchor::default(),
            show_screen_feedback: true,
            auto_hide_result: true,
            theme: "system".into(),
            reduced_motion: false,
        }
    }
}

impl Settings {
    pub fn provider_def(&self) -> &'static ProviderDef {
        PROVIDERS
            .iter()
            .find(|p| p.id == self.provider)
            .unwrap_or(&PROVIDERS[PROVIDERS.len() - 1])
    }

    /// `vendor:model` as `serve --app-provider` wants it.
    pub fn provider_spec(&self) -> String {
        let p = self.provider_def();
        let model = if self.model.trim().is_empty() && !p.scripted {
            p.default_model
        } else {
            self.model.trim()
        };
        if model.is_empty() {
            p.vendor.to_string()
        } else {
            format!("{}:{}", p.vendor, model)
        }
    }

    pub fn stt_spec(&self) -> String {
        let s = self.stt.trim();
        if s.is_empty() { "off".into() } else { s.to_string() }
    }

    /// Key environment variables the brain needs for the current settings.
    pub fn key_envs(&self) -> Vec<&'static str> {
        let mut out = Vec::new();
        if let Some(k) = self.provider_def().key_env {
            out.push(k);
        }
        let stt = self.stt.trim();
        if stt.starts_with("openai") && !out.contains(&"OPENAI_API_KEY") {
            out.push("OPENAI_API_KEY");
        }
        if stt.starts_with("deepgram") && !out.contains(&"DEEPGRAM_API_KEY") {
            out.push("DEEPGRAM_API_KEY");
        }
        out
    }

    /// Extra `serve` arguments: the planner model and voice settings.
    pub fn brain_args(&self) -> Vec<String> {
        let mut args = vec![
            "--app-provider".to_string(),
            self.provider_spec(),
            "--stt".to_string(),
            self.stt_spec(),
        ];
        let language = self.stt_language.trim();
        if !language.is_empty() && language.chars().all(|c| c.is_ascii_lowercase()) && language.len() <= 8 {
            args.push("--stt-language".into());
            args.push(language.to_string());
        }
        args
    }

    pub fn needs_key(&self) -> bool {
        match self.provider_def().key_env {
            Some(env) => load_key(env).is_none(),
            None => false,
        }
    }

    pub fn load() -> Settings {
        let path = settings_path();
        std::fs::read_to_string(&path)
            .ok()
            .and_then(|t| serde_json::from_str::<Settings>(&t).ok())
            .unwrap_or_default()
    }

    pub fn save(&self) -> Result<(), String> {
        let path = settings_path();
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir).map_err(|e| format!("cannot create {}: {e}", dir.display()))?;
        }
        let text = serde_json::to_string_pretty(self).map_err(|e| e.to_string())?;
        std::fs::write(&path, text).map_err(|e| format!("cannot write {}: {e}", path.display()))
    }
}

pub fn appdata_dir() -> PathBuf {
    let base = std::env::var_os("APPDATA")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            std::env::var_os("USERPROFILE")
                .filter(|v| !v.is_empty())
                .map(PathBuf::from)
        })
        .unwrap_or_else(|| PathBuf::from("."));
    base.join("Freefall")
}

pub fn settings_path() -> PathBuf {
    appdata_dir().join("settings.json")
}

// ---------------------------------------------------------------- Credential Manager

#[cfg(windows)]
mod creds {
    use windows::Win32::Security::Credentials::{
        CRED_PERSIST_LOCAL_MACHINE, CRED_TYPE_GENERIC, CREDENTIALW, CredDeleteW, CredFree, CredReadW, CredWriteW,
    };
    use windows::core::PWSTR;

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    pub fn store(env: &str, secret: &str) -> Result<(), String> {
        let mut target = wide(&format!("Freefall:{env}"));
        let mut blob = secret.as_bytes().to_vec();
        let cred = CREDENTIALW {
            Type: CRED_TYPE_GENERIC,
            TargetName: PWSTR(target.as_mut_ptr()),
            CredentialBlobSize: blob.len() as u32,
            CredentialBlob: blob.as_mut_ptr(),
            Persist: CRED_PERSIST_LOCAL_MACHINE,
            ..Default::default()
        };
        // SAFETY: every pointer in `cred` is valid for the call.
        unsafe { CredWriteW(&cred, 0) }.map_err(|e| format!("Credential Manager: {e}"))
    }

    pub fn load(env: &str) -> Option<String> {
        let target = wide(&format!("Freefall:{env}"));
        let mut ptr: *mut CREDENTIALW = std::ptr::null_mut();
        // SAFETY: the target is NUL-terminated; ptr is freed with CredFree below.
        if unsafe {
            CredReadW(
                windows::core::PCWSTR(target.as_ptr()),
                CRED_TYPE_GENERIC,
                None,
                &mut ptr,
            )
        }
        .is_err()
            || ptr.is_null()
        {
            return None;
        }
        // SAFETY: CredReadW returned a valid CREDENTIALW with a blob of CredentialBlobSize bytes.
        let value = unsafe {
            let c = &*ptr;
            let bytes = if c.CredentialBlob.is_null() || c.CredentialBlobSize == 0 {
                Vec::new()
            } else {
                std::slice::from_raw_parts(c.CredentialBlob, c.CredentialBlobSize as usize).to_vec()
            };
            CredFree(ptr as *const core::ffi::c_void);
            bytes
        };
        String::from_utf8(value)
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
    }

    pub fn delete(env: &str) -> Result<(), String> {
        let target = wide(&format!("Freefall:{env}"));
        // SAFETY: NUL-terminated target.
        match unsafe { CredDeleteW(windows::core::PCWSTR(target.as_ptr()), CRED_TYPE_GENERIC, None) } {
            Ok(()) => Ok(()),
            // Not found is fine: the key is gone either way.
            Err(_) => Ok(()),
        }
    }
}

#[cfg(windows)]
pub fn store_key(env: &str, secret: &str) -> Result<(), String> {
    if !KEY_ACCOUNTS.contains(&env) {
        return Err(format!("unknown key account {env}"));
    }
    let secret = secret.trim();
    if secret.is_empty() {
        return creds::delete(env);
    }
    creds::store(env, secret)
}

#[cfg(windows)]
pub fn load_key(env: &str) -> Option<String> {
    if !KEY_ACCOUNTS.contains(&env) {
        return None;
    }
    creds::load(env)
}

#[cfg(windows)]
pub fn delete_key(env: &str) -> Result<(), String> {
    if !KEY_ACCOUNTS.contains(&env) {
        return Err(format!("unknown key account {env}"));
    }
    creds::delete(env)
}

#[cfg(not(windows))]
pub fn store_key(_env: &str, _secret: &str) -> Result<(), String> {
    Err("Credential Manager is Windows only".into())
}

#[cfg(not(windows))]
pub fn load_key(_env: &str) -> Option<String> {
    None
}

#[cfg(not(windows))]
pub fn delete_key(_env: &str) -> Result<(), String> {
    Ok(())
}

// ---------------------------------------------------------------- Launch at login

/// Add or remove the `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
/// value so Freefall starts when the user signs in.
#[cfg(windows)]
pub fn set_launch_at_login(enabled: bool) -> Result<(), String> {
    use windows::Win32::Foundation::ERROR_SUCCESS;
    use windows::Win32::System::Registry::{
        HKEY_CURRENT_USER, KEY_SET_VALUE, REG_SZ, RegCloseKey, RegDeleteValueW, RegOpenKeyExW, RegSetValueExW,
    };
    use windows::core::PCWSTR;

    fn wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    let subkey = wide(r"Software\Microsoft\Windows\CurrentVersion\Run");
    let name = wide("Freefall");
    let mut key = windows::Win32::System::Registry::HKEY::default();
    // SAFETY: valid NUL-terminated strings and out pointer.
    let rc = unsafe {
        RegOpenKeyExW(
            HKEY_CURRENT_USER,
            PCWSTR(subkey.as_ptr()),
            Some(0),
            KEY_SET_VALUE,
            &mut key,
        )
    };
    if rc != ERROR_SUCCESS {
        return Err(format!("cannot open the Run registry key: {rc:?}"));
    }
    let result = if enabled {
        let exe = std::env::current_exe().map_err(|e| format!("cannot find this program: {e}"))?;
        let value = wide(&format!("\"{}\" --minimized", exe.display()));
        // SAFETY: the value is NUL-terminated; its byte length includes the terminator.
        let rc = unsafe {
            RegSetValueExW(
                key,
                PCWSTR(name.as_ptr()),
                Some(0),
                REG_SZ,
                Some(std::slice::from_raw_parts(value.as_ptr() as *const u8, value.len() * 2)),
            )
        };
        if rc == ERROR_SUCCESS {
            Ok(())
        } else {
            Err(format!("cannot set launch at login: {rc:?}"))
        }
    } else {
        // SAFETY: valid key and NUL-terminated name; missing value is fine.
        let _ = unsafe { RegDeleteValueW(key, PCWSTR(name.as_ptr())) };
        Ok(())
    };
    // SAFETY: key was opened above and is closed once.
    unsafe {
        let _ = RegCloseKey(key);
    }
    result
}

#[cfg(not(windows))]
pub fn set_launch_at_login(_enabled: bool) -> Result<(), String> {
    Ok(())
}

/// What the UI sees about the model and keys (never the key values).
pub fn settings_for_ui(s: &Settings) -> serde_json::Value {
    let p = s.provider_def();
    serde_json::json!({
        "provider": s.provider,
        "model": s.model,
        "stt": s.stt,
        "stt_language": s.stt_language,
        "mode": s.mode,
        "private_app": s.private_app,
        "drive_consent": s.drive_consent,
        "draw": s.draw,
        "voice_replies": s.voice_replies,
        "live_speak": s.live_speak,
        "launch_at_login": s.launch_at_login,
        "onboarded": s.onboarded,
        "hotkey": s.hotkey,
        "always_on_top": s.always_on_top,
        "idle_visibility": s.idle_visibility,
        "start_in_background": s.start_in_background,
        "show_screen_feedback": s.show_screen_feedback,
        "auto_hide_result": s.auto_hide_result,
        "theme": s.theme,
        "reduced_motion": s.reduced_motion,
        "provider_name": p.name,
        "provider_key_env": p.key_env,
        "key_saved": p.key_env.map(|e| load_key(e).is_some()).unwrap_or(false),
        "openai_key_saved": load_key("OPENAI_API_KEY").is_some(),
        "deepgram_key_saved": load_key("DEEPGRAM_API_KEY").is_some(),
        "needs_key": s.needs_key(),
        "spec": s.provider_spec(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn provider_spec_and_brain_args() {
        let mut s = Settings::default();
        assert_eq!(s.provider_spec(), "fake:demo");
        s.provider = "openai".into();
        s.model = "gpt-6-luna".into();
        assert_eq!(s.provider_spec(), "openai:gpt-6-luna");
        s.stt = "openai:gpt-4o-mini-transcribe".into();
        s.stt_language = "zh".into();
        assert_eq!(
            s.brain_args(),
            [
                "--app-provider",
                "openai:gpt-6-luna",
                "--stt",
                "openai:gpt-4o-mini-transcribe",
                "--stt-language",
                "zh"
            ]
        );
        assert_eq!(s.key_envs(), ["OPENAI_API_KEY"]);
    }

    #[test]
    fn default_provider_is_scripted_demo() {
        let s = Settings::default();
        assert!(s.provider_def().scripted);
        assert!(!s.needs_key());
        assert_eq!(s.stt_spec(), "off");
    }
}
