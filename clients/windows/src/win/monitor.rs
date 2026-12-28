//! The user-input monitor: WH_KEYBOARD_LL and WH_MOUSE_LL on a thread of its
//! own with a message loop. Every event is passed on (CallNextHookEx); a copy
//! goes to the session through a channel, via [`crate::hooks`]. Esc twice
//! stops everything; other user input while the agent works takes over.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use freefall_client_core::safety::UserEvent;
use windows::Win32::Foundation::{HINSTANCE, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, DispatchMessageW, GetMessageW, HC_ACTION, KBDLLHOOKSTRUCT, MSG, MSLLHOOKSTRUCT, PostThreadMessageW,
    SetWindowsHookExW, TranslateMessage, UnhookWindowsHookEx, WH_KEYBOARD_LL, WH_MOUSE_LL, WM_QUIT,
};

use crate::hooks::{self, Pumped};

static SINK: OnceLock<Mutex<Option<Sender<UserEvent>>>> = OnceLock::new();
/// Set when GetMessageW fails on the hook thread (the hooks are gone).
static LOST: AtomicBool = AtomicBool::new(false);
static CLOCK: OnceLock<Instant> = OnceLock::new();

fn now() -> f64 {
    CLOCK.get_or_init(Instant::now).elapsed().as_secs_f64()
}

/// Key or button presses and scrolls by the user (not the agent's own
/// tagged input), counted on the hook thread. Drive mode reads it between
/// typed characters to stop a long line at once (`keys::TypingWatch`); the
/// events still go to the session, which decides Esc twice or a takeover.
static USER_INPUT: AtomicU64 = AtomicU64::new(0);

/// The user-input count; `u64::MAX` once the hooks are lost (Esc twice can
/// no longer be seen, so typing stops).
pub fn user_input_count() -> u64 {
    if LOST.load(Ordering::SeqCst) {
        return u64::MAX;
    }
    USER_INPUT.load(Ordering::SeqCst)
}

fn forward(e: Option<UserEvent>) {
    if let Some(e) = &e
        && hooks::counts_as_user_input(e)
    {
        USER_INPUT.fetch_add(1, Ordering::SeqCst);
    }
    if let (Some(e), Some(sink)) = (e, SINK.get())
        && let Ok(guard) = sink.lock()
        && let Some(tx) = guard.as_ref()
    {
        let _ = tx.send(e);
    }
}

unsafe extern "system" fn keyboard(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, lparam points to a KBDLLHOOKSTRUCT.
        let k = unsafe { &*(lparam.0 as *const KBDLLHOOKSTRUCT) };
        let own = TALK.get().is_some()
            && own_window(unsafe { windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow() });
        filtered(
            hooks::keyboard(wparam.0 as u32, k.vkCode, k.dwExtraInfo, now()),
            k.vkCode,
            own,
        );
    }
    // SAFETY: always pass the event on; the monitor never swallows input.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

unsafe extern "system" fn mouse(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, lparam points to an MSLLHOOKSTRUCT.
        let m = unsafe { &*(lparam.0 as *const MSLLHOOKSTRUCT) };
        let own = TALK.get().is_some()
            && own_window(unsafe { windows::Win32::UI::WindowsAndMessaging::WindowFromPoint(m.pt) });
        filtered(hooks::mouse(wparam.0 as u32, m.dwExtraInfo, now()), 0, own);
    }
    // SAFETY: as above.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

pub struct Monitor {
    rx: Receiver<UserEvent>,
    thread: u32,
}

impl Monitor {
    /// Install both hooks. One monitor per process.
    pub fn start() -> Result<Monitor, String> {
        let (tx, rx) = channel();
        let sink = SINK.get_or_init(|| Mutex::new(None));
        *sink.lock().map_err(|_| "monitor: poisoned")? = Some(tx);
        now();
        let (ready_tx, ready_rx) = channel::<Result<u32, String>>();
        std::thread::Builder::new()
            .name("freefall-input-monitor".into())
            .spawn(move || {
                // SAFETY: hooks are installed and removed on this thread, which
                // runs the message loop they need.
                unsafe {
                    let module = GetModuleHandleW(None).ok().map(|m| HINSTANCE(m.0));
                    let kb = SetWindowsHookExW(WH_KEYBOARD_LL, Some(keyboard), module, 0);
                    let ms = SetWindowsHookExW(WH_MOUSE_LL, Some(mouse), module, 0);
                    let (kb, ms) = match (kb, ms) {
                        (Ok(kb), Ok(ms)) => (kb, ms),
                        (kb, ms) => {
                            if let Ok(h) = kb {
                                let _ = UnhookWindowsHookEx(h);
                            }
                            if let Ok(h) = ms {
                                let _ = UnhookWindowsHookEx(h);
                            }
                            let _ = ready_tx.send(Err("monitor: cannot install the low-level hooks".into()));
                            return;
                        }
                    };
                    let _ = ready_tx.send(Ok(GetCurrentThreadId()));
                    let mut msg = MSG::default();
                    loop {
                        match hooks::pumped(GetMessageW(&mut msg, None, 0, 0).0) {
                            Pumped::Message => {
                                let _ = TranslateMessage(&msg);
                                DispatchMessageW(&msg);
                            }
                            Pumped::Quit => break,
                            Pumped::Failed => {
                                // Never spin on -1: end the loop and stop the session.
                                LOST.store(true, Ordering::SeqCst);
                                break;
                            }
                        }
                    }
                    let _ = UnhookWindowsHookEx(kb);
                    let _ = UnhookWindowsHookEx(ms);
                }
            })
            .map_err(|e| format!("monitor: {e}"))?;
        let thread = ready_rx
            .recv_timeout(Duration::from_secs(5))
            .map_err(|_| "monitor: hook thread did not start")??;
        Ok(Monitor { rx, thread })
    }

    /// Everything the user did since the last call. If the hook thread died,
    /// Esc twice can no longer be seen: report it as pressed (fail-safe).
    pub fn drain(&self) -> Vec<UserEvent> {
        let mut events: Vec<UserEvent> = self.rx.try_iter().collect();
        if let Some(slot) = TALK.get()
            && let Ok(mut guard) = slot.lock()
            && let Some(chord) = guard.as_mut()
        {
            events.extend(chord.expired(now()));
        }
        if LOST.swap(false, Ordering::SeqCst) {
            events.extend(hooks::hooks_lost(now()));
        }
        events
    }
}

impl Drop for Monitor {
    fn drop(&mut self) {
        if let Some(sink) = SINK.get()
            && let Ok(mut g) = sink.lock()
        {
            *g = None;
        }
        // SAFETY: ends the hook thread's message loop; it unhooks itself.
        unsafe {
            let _ = PostThreadMessageW(self.thread, WM_QUIT, WPARAM(0), LPARAM(0));
        }
    }
}

// The app opts in after installing its talk hotkey. CLI consumers retain the
// original behaviour. These filters affect only our copy of the event, never
// the Windows hook chain. Any unmatched modifier expires as real user input.
#[derive(Default)]
struct Chord {
    key: u32,
    wanted: u8,
    held: u8,
    buffered: Vec<UserEvent>,
    pressed: bool,
}

impl Chord {
    fn expired(&mut self, t: f64) -> Vec<UserEvent> {
        if self.buffered.first().is_some_and(|e| t - e.t >= 0.28) {
            self.held = 0;
            return std::mem::take(&mut self.buffered);
        }
        vec![]
    }
    fn process(&mut self, e: UserEvent, vk: u32, own: bool) -> Vec<UserEvent> {
        use freefall_client_core::safety::UserEventKind::{KeyDown, KeyUp};
        let mut out = self.expired(e.t);
        if e.tag == freefall_client_core::safety::EVENT_TAG {
            return out;
        }
        let modifier = match vk {
            0xA2 | 0xA3 | 0x11 => 1,
            0xA4 | 0xA5 | 0x12 => 2,
            0xA0 | 0xA1 | 0x10 => 4,
            0x5B | 0x5C => 8,
            _ => 0,
        };
        if matches!(e.kind, KeyUp) {
            if vk == self.key || modifier != 0 {
                self.pressed = false;
            }
            self.held &= !modifier;
            if modifier != 0 {
                out.append(&mut self.buffered);
            }
            return out;
        }
        if matches!(e.kind, KeyDown { escape: true }) {
            out.append(&mut self.buffered);
            out.push(e);
            return out;
        }
        // Editing a field or operating a control inside the host must not
        // be mistaken for editing the target document.
        if own {
            return out;
        }
        if self.wanted & modifier != 0 {
            self.held |= modifier;
            if !self.pressed && self.buffered.len() < 8 {
                self.buffered.push(e);
            }
            return out;
        }
        if vk == self.key && (self.pressed || self.held == self.wanted) {
            self.pressed = true;
            self.buffered.clear();
            return out;
        }
        self.held = 0;
        self.pressed = false;
        out.append(&mut self.buffered);
        out.push(e);
        out
    }
}
static TALK: OnceLock<Mutex<Option<Chord>>> = OnceLock::new();

pub fn configure_talk_key(key: u32, ctrl: bool, alt: bool, shift: bool, win: bool) {
    if let Ok(mut slot) = TALK.get_or_init(|| Mutex::new(None)).lock() {
        *slot = (key != 0).then(|| Chord {
            key,
            wanted: ctrl as u8 | (alt as u8) << 1 | (shift as u8) << 2 | (win as u8) << 3,
            ..Default::default()
        });
    }
}
fn own_window(hwnd: windows::Win32::Foundation::HWND) -> bool {
    use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor, GetWindowThreadProcessId};
    if hwnd.0.is_null() {
        return false;
    }
    let mut pid = 0;
    // SAFETY: queries only. A browser child may belong to WebView2; the
    // root top-level window is owned by our process.
    unsafe {
        let root = GetAncestor(hwnd, GA_ROOT);
        GetWindowThreadProcessId(root, Some(&mut pid));
    }
    pid == std::process::id()
}
fn filtered(e: Option<UserEvent>, vk: u32, own: bool) {
    let Some(e) = e else {
        return;
    };
    // Stop in-flight native typing immediately, before chord disambiguation.
    if let Some(slot) = TALK.get()
        && let Ok(mut guard) = slot.lock()
        && let Some(chord) = guard.as_mut()
    {
        if hooks::counts_as_user_input(&e) {
            USER_INPUT.fetch_add(1, Ordering::SeqCst);
        }
        for event in chord.process(e, vk, own) {
            forward(Some(event));
        }
    } else {
        forward(Some(e));
    }
}
#[cfg(test)]
mod talk_tests {
    use super::*;
    use freefall_client_core::safety::{Decision, InputArbiter, UserEventKind};
    fn key(vk: u32, t: f64) -> UserEvent {
        hooks::keyboard(0x100, vk, 0, t).unwrap()
    }
    #[test]
    fn exact_ptt_never_masks_an_extra_key_or_external_click() {
        for i in 0..100 {
            let mut c = Chord {
                key: 32,
                wanted: 6,
                ..Default::default()
            };
            let t = i as f64 / 1000.;
            assert!(c.process(key(18, 0.), 18, false).is_empty());
            assert!(c.process(key(16, t), 16, false).is_empty());
            assert!(c.process(key(32, t + 0.1), 32, false).is_empty());
            assert_eq!(c.process(key(65, t + 0.15), 65, false).len(), 1);
            let m = UserEvent {
                kind: UserEventKind::MouseDown,
                tag: 0,
                t: t + 0.2,
            };
            assert!(c.process(m, 0, true).is_empty());
            assert_eq!(c.process(m, 0, false), vec![m]);
        }
    }
    #[test]
    fn incomplete_modifier_and_double_escape_always_reach_arbiter() {
        let mut c = Chord {
            key: 32,
            wanted: 6,
            ..Default::default()
        };
        assert!(c.process(key(18, 0.), 18, false).is_empty());
        assert_eq!(c.expired(0.29).len(), 1);
        let mut gate = InputArbiter::default();
        for (time, decision) in [(0.3, Decision::Interrupt), (0.35, Decision::KillAll)] {
            let out = c.process(key(27, time), 27, true);
            assert_eq!(gate.observe(out[0], true), decision);
        }
    }
}
