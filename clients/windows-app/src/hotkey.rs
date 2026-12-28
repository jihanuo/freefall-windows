//! The global push-to-talk shortcut: a low-level keyboard hook on a thread
//! of its own (WH_KEYBOARD_LL), never swallowing input (always
//! CallNextHookEx). Hold the chord to talk, release to finish.
//!
//! Default chord on Windows: Ctrl+Alt+Space. Ctrl+Space (the Mac default)
//! toggles the input method on Chinese Windows, Ctrl+Shift switches keyboard
//! layouts, and Alt+Space opens the window menu, so the app picks a chord
//! with fewer conflicts and lets the user choose another in Settings.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Sender, channel};
use std::sync::{Mutex, OnceLock};
use std::time::Duration;

use windows::Win32::Foundation::{LPARAM, LRESULT, WPARAM};
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, DispatchMessageW, GetMessageW, HC_ACTION, KBDLLHOOKSTRUCT, MSG, PM_NOREMOVE, PeekMessageW,
    PostThreadMessageW, SetWindowsHookExW, TranslateMessage, UnhookWindowsHookEx, WH_KEYBOARD_LL, WM_KEYDOWN, WM_KEYUP,
    WM_QUIT, WM_SYSKEYDOWN, WM_SYSKEYUP,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HotkeyEvent {
    /// The talk chord went down: start listening.
    PttDown,
    /// The chord was released (or a modifier let go): stop listening.
    PttUp,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Hotkey {
    pub ctrl: bool,
    pub alt: bool,
    pub shift: bool,
    pub win: bool,
    pub vk: u32,
}

impl Hotkey {
    /// Parse "ctrl+alt+space", "ctrl+shift+space", "alt+space", "f9", ...
    pub fn parse(spec: &str) -> Result<Hotkey, String> {
        let mut hk = Hotkey {
            ctrl: false,
            alt: false,
            shift: false,
            win: false,
            vk: 0,
        };
        let mut main = None;
        for part in spec.split('+').map(|p| p.trim().to_ascii_lowercase()) {
            if part.is_empty() {
                continue;
            }
            match part.as_str() {
                "ctrl" | "control" => hk.ctrl = true,
                "alt" | "option" => hk.alt = true,
                "shift" => hk.shift = true,
                "win" | "super" | "meta" => hk.win = true,
                other => {
                    if main.is_some() {
                        return Err(format!("shortcut {spec:?} names more than one key"));
                    }
                    main = Some(vk_of(other).ok_or_else(|| format!("unknown key {other:?} in shortcut"))?);
                }
            }
        }
        let vk = main.ok_or_else(|| format!("shortcut {spec:?} has no key"))?;
        hk.vk = vk;
        if !(hk.ctrl || hk.alt || hk.shift || hk.win) {
            return Err(format!("shortcut {spec:?} needs Ctrl, Alt, Shift or Win"));
        }
        Ok(hk)
    }

    /// A talk command requires exactly the selected modifiers.
    fn held(&self, mods: Mods) -> bool {
        self.ctrl == mods.ctrl && self.alt == mods.alt && self.shift == mods.shift && self.win == mods.win
    }

    /// A readable label like the settings box shows.
    pub fn label(&self) -> String {
        let mut parts: Vec<String> = Vec::new();
        if self.ctrl {
            parts.push("Ctrl".into());
        }
        if self.alt {
            parts.push("Alt".into());
        }
        if self.shift {
            parts.push("Shift".into());
        }
        if self.win {
            parts.push("Win".into());
        }
        parts.push(key_name(self.vk));
        parts.join("+")
    }
}

fn key_name(vk: u32) -> String {
    match vk {
        0x20 => "Space".into(),
        0x0D => "Enter".into(),
        0x09 => "Tab".into(),
        0x08 => "Backspace".into(),
        0x1B => "Esc".into(),
        0x25..=0x28 => ["Left", "Up", "Right", "Down"][(vk - 0x25) as usize].to_string(),
        0x30..=0x39 => ((vk as u8) as char).to_string(),
        0x41..=0x5A => ((vk as u8) as char).to_string(),
        0x70..=0x87 => format!("F{}", vk - 0x6F),
        _ => format!("VK{vk:02X}"),
    }
}

fn vk_of(name: &str) -> Option<u32> {
    match name {
        "space" | "spacebar" => Some(0x20),
        "enter" | "return" => Some(0x0D),
        "tab" => Some(0x09),
        "esc" | "escape" => Some(0x1B),
        "backspace" => Some(0x08),
        "up" => Some(0x26),
        "down" => Some(0x28),
        "left" => Some(0x25),
        "right" => Some(0x27),
        s if s.len() == 1 => {
            let c = s.chars().next()?;
            if c.is_ascii_alphabetic() {
                Some(c.to_ascii_uppercase() as u32)
            } else if c.is_ascii_digit() {
                Some(c as u32)
            } else {
                None
            }
        }
        s if s.starts_with('f') && s.len() <= 3 => {
            let n: u32 = s[1..].parse().ok()?;
            (1..=24).contains(&n).then_some(0x6F + n)
        }
        _ => None,
    }
}

#[derive(Debug, Clone, Copy, Default)]
struct Mods {
    ctrl: bool,
    alt: bool,
    shift: bool,
    win: bool,
}

impl Mods {
    fn apply(&mut self, vk: u32, down: bool) {
        match vk {
            0xA2 | 0xA3 | 0x11 => self.ctrl = down,
            0xA4 | 0xA5 | 0x12 => self.alt = down,
            0xA0 | 0xA1 | 0x10 => self.shift = down,
            0x5B | 0x5C => self.win = down,
            _ => {}
        }
    }
}

fn is_modifier(vk: u32) -> bool {
    matches!(vk, 0xA0..=0xA5 | 0x11 | 0x12 | 0x10 | 0x5B | 0x5C)
}

struct Sink {
    hotkey: Hotkey,
    tx: Sender<HotkeyEvent>,
}

static SINK: OnceLock<Mutex<Option<Sink>>> = OnceLock::new();
static ACTIVE: AtomicBool = AtomicBool::new(false);
static MODS: OnceLock<Mutex<Mods>> = OnceLock::new();

fn emit(ev: HotkeyEvent) {
    if let Some(sink) = SINK.get()
        && let Ok(g) = sink.lock()
        && let Some(s) = g.as_ref()
    {
        let _ = s.tx.send(ev);
    }
}

unsafe extern "system" fn keyboard(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, lparam points to a KBDLLHOOKSTRUCT.
        let k = unsafe { &*(lparam.0 as *const KBDLLHOOKSTRUCT) };
        let msg = wparam.0 as u32;
        let down = msg == WM_KEYDOWN || msg == WM_SYSKEYDOWN;
        let up = msg == WM_KEYUP || msg == WM_SYSKEYUP;
        let vk = k.vkCode;
        if (down || up) && k.dwExtraInfo as i64 != freefall_client_core::safety::EVENT_TAG {
            let mods_cell = MODS.get_or_init(|| Mutex::new(Mods::default()));
            let mut mods = mods_cell.lock().unwrap_or_else(|e| e.into_inner());
            mods.apply(vk, down);
            let hotkey = match SINK.get() {
                Some(s) => match s.lock() {
                    Ok(g) => g.as_ref().map(|s| s.hotkey),
                    Err(_) => None,
                },
                None => None,
            };
            if let Some(hk) = hotkey {
                if down && !is_modifier(vk) && vk == hk.vk && hk.held(*mods) && !ACTIVE.swap(true, Ordering::SeqCst) {
                    drop(mods);
                    emit(HotkeyEvent::PttDown);
                } else if up
                    && ACTIVE.load(Ordering::SeqCst)
                    && (vk == hk.vk || is_modifier(vk))
                    && ACTIVE.swap(false, Ordering::SeqCst)
                {
                    drop(mods);
                    emit(HotkeyEvent::PttUp);
                }
            }
        }
    }
    // SAFETY: always pass the event on; the hook never swallows input.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

pub struct HotkeyMonitor {
    thread: u32,
}

impl HotkeyMonitor {
    /// Install the hook for `hotkey`. One monitor per process.
    pub fn start(hotkey: Hotkey, on_event: impl FnMut(HotkeyEvent) + Send + 'static) -> Result<HotkeyMonitor, String> {
        let (tx, rx) = channel::<HotkeyEvent>();
        let sink = SINK.get_or_init(|| Mutex::new(None));
        *sink.lock().map_err(|_| "hotkey: poisoned")? = Some(Sink { hotkey, tx });
        ACTIVE.store(false, Ordering::SeqCst);
        if let Some(m) = MODS.get() {
            *m.lock().unwrap_or_else(|e| e.into_inner()) = Mods::default();
        }
        // Reader thread turns events into the caller's callback.
        std::thread::Builder::new()
            .name("freefall-hotkey-events".into())
            .spawn(move || {
                let mut cb = on_event;
                while let Ok(ev) = rx.recv() {
                    cb(ev);
                }
            })
            .map_err(|e| format!("hotkey: {e}"))?;
        let (ready_tx, ready_rx) = channel::<Result<u32, String>>();
        std::thread::Builder::new()
            .name("freefall-hotkey-hook".into())
            .spawn(move || {
                // SAFETY: the hook is installed and removed on this thread,
                // which runs the message loop low-level hooks need.
                unsafe {
                    let mut qmsg = MSG::default();
                    let _ = PeekMessageW(&mut qmsg, None, 0, 0, PM_NOREMOVE);
                    let hook = match SetWindowsHookExW(WH_KEYBOARD_LL, Some(keyboard), None, 0) {
                        Ok(h) => h,
                        Err(_) => {
                            let _ = ready_tx.send(Err("hotkey: cannot install the keyboard hook".into()));
                            return;
                        }
                    };
                    let _ = ready_tx.send(Ok(GetCurrentThreadId()));
                    let mut msg = MSG::default();
                    loop {
                        match GetMessageW(&mut msg, None, 0, 0).0 {
                            0 | -1 => break,
                            _ => {
                                let _ = TranslateMessage(&msg);
                                DispatchMessageW(&msg);
                            }
                        }
                    }
                    let _ = UnhookWindowsHookEx(hook);
                }
            })
            .map_err(|e| format!("hotkey: {e}"))?;
        let thread = ready_rx
            .recv_timeout(Duration::from_secs(5))
            .map_err(|_| "hotkey: hook thread did not start")??;
        freefall_windows::win::monitor::configure_talk_key(
            hotkey.vk,
            hotkey.ctrl,
            hotkey.alt,
            hotkey.shift,
            hotkey.win,
        );
        Ok(HotkeyMonitor { thread })
    }
}

impl Drop for HotkeyMonitor {
    fn drop(&mut self) {
        freefall_windows::win::monitor::configure_talk_key(0, false, false, false, false);
        if let Some(sink) = SINK.get()
            && let Ok(mut g) = sink.lock()
        {
            *g = None;
        }
        ACTIVE.store(false, Ordering::SeqCst);
        // SAFETY: ends the hook thread's message loop; it unhooks itself.
        unsafe {
            let _ = PostThreadMessageW(self.thread, WM_QUIT, WPARAM(0), LPARAM(0));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_the_default_and_others() {
        let hk = Hotkey::parse("ctrl+alt+space").unwrap();
        assert!(hk.ctrl && hk.alt && !hk.shift && hk.vk == 0x20);
        assert_eq!(hk.label(), "Ctrl+Alt+Space");
        let f9 = Hotkey::parse("shift+f9").unwrap();
        assert_eq!((f9.shift, f9.vk), (true, 0x78));
        assert!(Hotkey::parse("space").is_err(), "needs a modifier");
        assert!(Hotkey::parse("ctrl+nope").is_err());
    }

    #[test]
    fn hook_reports_ptt_down_and_up_for_injected_keys() {
        use windows::Win32::UI::Input::KeyboardAndMouse::{
            KEYEVENTF_KEYUP, VK_CONTROL, VK_MENU, VK_SPACE, keybd_event,
        };
        let hk = Hotkey::parse("ctrl+alt+space").unwrap();
        let (tx, rx) = channel::<HotkeyEvent>();
        let _m = HotkeyMonitor::start(hk, move |ev| {
            let _ = tx.send(ev);
        })
        .unwrap();
        // SAFETY: injecting keyboard events for the hook this test installed.
        unsafe {
            keybd_event(VK_CONTROL.0 as u8, 0, Default::default(), 0);
            keybd_event(VK_MENU.0 as u8, 0, Default::default(), 0);
            std::thread::sleep(Duration::from_millis(50));
            keybd_event(VK_SPACE.0 as u8, 0, Default::default(), 0);
        }
        let down = rx.recv_timeout(Duration::from_secs(2));
        // SAFETY: releasing the injected keys.
        unsafe {
            keybd_event(VK_SPACE.0 as u8, 0, KEYEVENTF_KEYUP, 0);
            std::thread::sleep(Duration::from_millis(50));
            keybd_event(VK_MENU.0 as u8, 0, KEYEVENTF_KEYUP, 0);
            keybd_event(VK_CONTROL.0 as u8, 0, KEYEVENTF_KEYUP, 0);
        }
        assert_eq!(down, Ok(HotkeyEvent::PttDown));
        let up = rx.recv_timeout(Duration::from_secs(2));
        assert_eq!(up, Ok(HotkeyEvent::PttUp));
    }

    #[test]
    fn modifier_state_and_chord_matching() {
        let hk = Hotkey::parse("ctrl+alt+space").unwrap();
        let mut m = Mods::default();
        assert!(!hk.held(m));
        m.apply(0xA2, true);
        m.apply(0xA4, true);
        assert!(hk.held(m));
        assert!(!hk.held(Mods::default()));
        m.apply(0xA2, false);
        assert!(!hk.held(m));
    }
}
