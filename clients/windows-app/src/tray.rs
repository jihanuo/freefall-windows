//! The system tray icon (notification area) and its menu, on a thread of
//! its own with a hidden window and message loop. Also the single-instance
//! signal: a second launch posts WM_APP_SHOW to this window and exits.

use std::path::Path;
use std::sync::mpsc::{Sender, channel};
use std::sync::{Mutex, OnceLock};
use std::time::Duration;

use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, POINT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::{CreateMutexW, GetCurrentThreadId};
use windows::Win32::UI::Shell::{
    NIF_ICON, NIF_MESSAGE, NIF_TIP, NIM_ADD, NIM_DELETE, NOTIFYICONDATAW, Shell_NotifyIconW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    AppendMenuW, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyIcon, DestroyMenu, DispatchMessageW,
    FindWindowW, GetCursorPos, GetMessageW, IMAGE_ICON, LR_LOADFROMFILE, LoadImageW, MB_ICONINFORMATION, MB_OK,
    MF_SEPARATOR, MF_STRING, MessageBoxW, PostMessageW, RegisterClassW, SetForegroundWindow, TrackPopupMenu,
    TranslateMessage, WINDOW_EX_STYLE, WINDOW_STYLE, WM_APP, WM_COMMAND, WM_CONTEXTMENU, WM_DESTROY, WM_LBUTTONDBLCLK,
    WM_LBUTTONUP, WM_NULL, WM_QUIT, WM_RBUTTONUP, WNDCLASSW,
};
use windows::core::{PCWSTR, w};

pub const TRAY_CLASS: &str = "FreefallTrayClass";
const TRAY_TITLE: &str = "FreefallTray";
const WM_TRAY: u32 = WM_APP + 1;
const WM_APP_SHOW: u32 = WM_APP + 2;
const CMD_OPEN: usize = 1;
const CMD_QUICK: usize = 2;
const CMD_STOP: usize = 3;
const CMD_QUIT: usize = 4;
const MUTEX_NAME: &str = "Local\\FreefallAppWindows";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TrayEvent {
    /// Left click or "Open Freefall": show the main window.
    Show,
    /// "Quick input": open the floating quick panel without the Manager.
    Quick,
    /// "Stop": stop the running task / live voice.
    Stop,
    /// "Quit Freefall": exit.
    Quit,
}

/// The tray menu item id mapped to its event. Kept as a function so the
/// mapping is testable without a window procedure.
fn command_event(id: usize) -> Option<TrayEvent> {
    match id {
        CMD_OPEN => Some(TrayEvent::Show),
        CMD_QUICK => Some(TrayEvent::Quick),
        CMD_STOP => Some(TrayEvent::Stop),
        CMD_QUIT => Some(TrayEvent::Quit),
        _ => None,
    }
}

static SINK: OnceLock<Mutex<Option<Sender<TrayEvent>>>> = OnceLock::new();

fn emit(ev: TrayEvent) {
    if let Some(sink) = SINK.get()
        && let Ok(g) = sink.lock()
        && let Some(tx) = g.as_ref()
    {
        let _ = tx.send(ev);
    }
}

fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn wide_into<const N: usize>(s: &str) -> [u16; N] {
    let mut out = [0u16; N];
    for (i, c) in s.encode_utf16().take(N - 1).enumerate() {
        out[i] = c;
    }
    out
}

unsafe extern "system" fn wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match msg {
        WM_TRAY => {
            // SAFETY: lparam carries the notification event in its low word.
            let event = (lparam.0 & 0xFFFF) as u32;
            if event == WM_LBUTTONUP || event == WM_LBUTTONDBLCLK {
                emit(TrayEvent::Show);
            } else if event == WM_RBUTTONUP || event == WM_CONTEXTMENU {
                // SAFETY: a menu built for this one call, tracked and destroyed.
                unsafe {
                    if let Ok(menu) = CreatePopupMenu() {
                        let _ = AppendMenuW(menu, MF_STRING, CMD_OPEN, w!("Open Freefall"));
                        let _ = AppendMenuW(menu, MF_STRING, CMD_QUICK, w!("Quick input"));
                        let _ = AppendMenuW(menu, MF_STRING, CMD_STOP, w!("Stop"));
                        let _ = AppendMenuW(menu, MF_SEPARATOR, 0, PCWSTR::null());
                        let _ = AppendMenuW(menu, MF_STRING, CMD_QUIT, w!("Quit Freefall"));
                        let mut pt = POINT::default();
                        let _ = GetCursorPos(&mut pt);
                        // Required so the menu closes when the user clicks elsewhere.
                        let _ = SetForegroundWindow(hwnd);
                        let _ = TrackPopupMenu(
                            menu,
                            windows::Win32::UI::WindowsAndMessaging::TPM_RIGHTBUTTON,
                            pt.x,
                            pt.y,
                            Some(0),
                            hwnd,
                            None,
                        );
                        let _ = PostMessageW(Some(hwnd), WM_NULL, WPARAM(0), LPARAM(0));
                        let _ = DestroyMenu(menu);
                    }
                }
            }
            LRESULT(0)
        }
        WM_COMMAND => {
            // The menu item id is the low word of wparam; unknown ids (another
            // window's command) are ignored.
            if let Some(ev) = command_event(wparam.0 & 0xFFFF) {
                emit(ev);
            }
            LRESULT(0)
        }
        WM_DESTROY => {
            // SAFETY: ends the thread's message loop.
            unsafe {
                let _ = PostMessageW(None, WM_QUIT, WPARAM(0), LPARAM(0));
            }
            LRESULT(0)
        }
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

/// A second launch: tell the running instance to show its window.
pub fn signal_existing() -> bool {
    let class = wide(TRAY_CLASS);
    let title = wide(TRAY_TITLE);
    // SAFETY: both strings are NUL-terminated; a missing window yields an error.
    if let Ok(hwnd) = unsafe { FindWindowW(PCWSTR(class.as_ptr()), PCWSTR(title.as_ptr())) } {
        if !hwnd.0.is_null() {
            // SAFETY: posting a private message to the running instance.
            let _ = unsafe { PostMessageW(Some(hwnd), WM_APP_SHOW, WPARAM(0), LPARAM(0)) };
            return true;
        }
    }
    false
}

/// Hold the single-instance mutex for as long as Freefall runs.
pub struct InstanceLock {
    _handle: windows::Win32::Foundation::HANDLE,
}

pub fn lock_single_instance() -> Option<InstanceLock> {
    let name = wide(MUTEX_NAME);
    // SAFETY: creates or opens the named mutex; the handle is kept for the process lifetime.
    let handle = unsafe { CreateMutexW(None, false, PCWSTR(name.as_ptr())) }.ok()?;
    // ERROR_ALREADY_EXISTS = 183
    // SAFETY: GetLastError reads the calling thread's last error.
    if unsafe { windows::Win32::Foundation::GetLastError() }.0 == 183 {
        return None;
    }
    Some(InstanceLock { _handle: handle })
}

pub struct Tray {
    thread: u32,
}

impl Tray {
    /// Add the tray icon and show the hidden owner window. `icon` is the path
    /// to a `.ico`; without one a standard icon is shown.
    pub fn start(icon: Option<&Path>, on_event: impl FnMut(TrayEvent) + Send + 'static) -> Result<Tray, String> {
        let (tx, rx) = channel::<TrayEvent>();
        let sink = SINK.get_or_init(|| Mutex::new(None));
        *sink.lock().map_err(|_| "tray: poisoned")? = Some(tx);
        std::thread::Builder::new()
            .name("freefall-tray-events".into())
            .spawn(move || {
                let mut cb = on_event;
                while let Ok(ev) = rx.recv() {
                    cb(ev);
                }
            })
            .map_err(|e| format!("tray: {e}"))?;
        let icon_path = icon.map(|p| p.to_path_buf());
        let (ready_tx, ready_rx) = channel::<Result<u32, String>>();
        std::thread::Builder::new()
            .name("freefall-tray".into())
            .spawn(move || {
                // SAFETY: all Win32 handles below are created and destroyed on this thread.
                unsafe {
                    let module = GetModuleHandleW(None).ok().map(|m| m.0);
                    let hinstance = HINSTANCE(module.unwrap_or_default());
                    let class_name = wide(TRAY_CLASS);
                    let title = wide(TRAY_TITLE);
                    let wc = WNDCLASSW {
                        lpfnWndProc: Some(wndproc),
                        hInstance: hinstance,
                        lpszClassName: PCWSTR(class_name.as_ptr()),
                        ..Default::default()
                    };
                    RegisterClassW(&wc);
                    let hwnd = match CreateWindowExW(
                        WINDOW_EX_STYLE(0),
                        PCWSTR(class_name.as_ptr()),
                        PCWSTR(title.as_ptr()),
                        WINDOW_STYLE(0),
                        0,
                        0,
                        0,
                        0,
                        None,
                        None,
                        Some(hinstance),
                        None,
                    ) {
                        Ok(h) => h,
                        Err(e) => {
                            let _ = ready_tx.send(Err(format!("tray window: {e}")));
                            return;
                        }
                    };
                    let hicon = icon_path
                        .as_deref()
                        .and_then(|p| {
                            let w = wide(&p.to_string_lossy());
                            LoadImageW(None, PCWSTR(w.as_ptr()), IMAGE_ICON, 0, 0, LR_LOADFROMFILE)
                                .ok()
                                .map(|h| windows::Win32::UI::WindowsAndMessaging::HICON(h.0))
                        })
                        .unwrap_or_default();
                    let nid = NOTIFYICONDATAW {
                        cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
                        hWnd: hwnd,
                        uID: 1,
                        uFlags: NIF_ICON | NIF_MESSAGE | NIF_TIP,
                        uCallbackMessage: WM_TRAY,
                        hIcon: hicon,
                        szTip: wide_into("Freefall"),
                        ..Default::default()
                    };
                    // SAFETY: nid is fully initialized for the add call.
                    let added = Shell_NotifyIconW(NIM_ADD, &nid).as_bool();
                    if !added {
                        // A stale icon from an earlier run can survive a crash: replace it.
                        let _ = Shell_NotifyIconW(windows::Win32::UI::Shell::NIM_DELETE, &nid);
                        let _ = Shell_NotifyIconW(NIM_ADD, &nid);
                    }
                    let _ = ready_tx.send(Ok(GetCurrentThreadId()));
                    let mut msg = windows::Win32::UI::WindowsAndMessaging::MSG::default();
                    loop {
                        let r = GetMessageW(&mut msg, None, 0, 0).0;
                        if r == 0 || r == -1 {
                            break;
                        }
                        let _ = TranslateMessage(&msg);
                        DispatchMessageW(&msg);
                    }
                    let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
                    if !hicon.0.is_null() {
                        let _ = DestroyIcon(hicon);
                    }
                }
            })
            .map_err(|e| format!("tray: {e}"))?;
        let thread = ready_rx
            .recv_timeout(Duration::from_secs(5))
            .map_err(|_| "tray: thread did not start")??;
        Ok(Tray { thread })
    }
}

impl Drop for Tray {
    fn drop(&mut self) {
        if let Some(sink) = SINK.get()
            && let Ok(mut g) = sink.lock()
        {
            *g = None;
        }
        // SAFETY: ends the tray thread's message loop; it removes the icon.
        unsafe {
            let _ = PostMessageW(None, WM_QUIT, WPARAM(0), LPARAM(0));
            let _ = self.thread;
        }
    }
}

/// A plain message box (single-instance notice, fatal startup errors).
pub fn message_box(title: &str, text: &str) {
    let t = wide(title);
    let m = wide(text);
    // SAFETY: both strings are NUL-terminated; MB_OK shows and returns after OK.
    unsafe {
        MessageBoxW(None, PCWSTR(m.as_ptr()), PCWSTR(t.as_ptr()), MB_OK | MB_ICONINFORMATION);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn menu_items_map_to_events() {
        // The four items the menu adds, and the Windows ids they carry.
        assert_eq!(command_event(CMD_OPEN), Some(TrayEvent::Show));
        assert_eq!(command_event(CMD_QUICK), Some(TrayEvent::Quick));
        assert_eq!(command_event(CMD_STOP), Some(TrayEvent::Stop));
        assert_eq!(command_event(CMD_QUIT), Some(TrayEvent::Quit));
        assert_eq!(command_event(0), None);
        assert_eq!(command_event(99), None);
        // Ids must not collide, or "Quick input" would open the Manager.
        let ids = [CMD_OPEN, CMD_QUICK, CMD_STOP, CMD_QUIT];
        for (i, a) in ids.iter().enumerate() {
            for b in &ids[i + 1..] {
                assert_ne!(a, b);
            }
        }
    }
}
