//! UI Automation events for the bound target (F2).
//!
//! Focus, structure and property events only mark "refresh pending": the
//! callback never reads a control, never builds a payload and never logs a
//! value. The existing capture path reads the controls (`WinAx::tree`, on
//! every frame, on `ax.query` and before an element action), so that is
//! where the mark is taken and the table is read again.
//!
//! Privacy: the only property ever fetched for an event element is the
//! process id, from an event cache request that holds nothing else. An
//! element of another process does not mark. Value is never subscribed, and
//! the new-value argument of a property event is left unread, so a password
//! field's text cannot travel through an event. Nothing outside the target
//! is read, logged or sent.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

use freefall_client_core::backend::RefreshMark;
use freefall_client_core::clock;

use crate::uia::property;

/// Only the process id is cached for an event element.
pub const CACHE: [i32; 1] = [property::PROCESS_ID];
/// Property events that change what a table shows. Never Value (30045) or
/// LegacyIAccessibleValue (30093).
pub const PROPERTY_EVENTS: [i32; 6] = [
    property::NAME,
    property::IS_ENABLED,
    property::BOUNDING_RECTANGLE,
    property::CONTROL_TYPE,
    IS_OFFSCREEN,
    property::IS_DIALOG,
];
/// The same without IsDialog, which an older system refuses.
pub const PROPERTY_EVENTS_OLD: [i32; 5] = [
    property::NAME,
    property::IS_ENABLED,
    property::BOUNDING_RECTANGLE,
    property::CONTROL_TYPE,
    IS_OFFSCREEN,
];
const IS_OFFSCREEN: i32 = 30022;

/// Does an event element of this process belong to the target?
pub fn concerns(target_pid: u32, pid: i32) -> bool {
    target_pid != 0 && pid >= 0 && pid as u32 == target_pid
}

/// "Something changed, read the controls again." A callback only marks; the
/// capture thread takes. Ten events in a row cause one refresh.
///
/// The only state beyond the flag is bookkeeping: when the current burst
/// started (so the reader can report the event's time) and how many events
/// it held (so the reader can count them). No property, name or value of
/// any element ever enters here.
#[derive(Debug, Default)]
pub struct PendingRefresh {
    pending: AtomicBool,
    /// Every event since the start, for diagnostics.
    marks: AtomicU64,
    /// Process-clock milliseconds of the current burst's first mark.
    marked_at: AtomicU64,
    /// Events in the current burst; reset when it is taken.
    burst: AtomicU64,
}

impl PendingRefresh {
    pub fn new() -> Self {
        Self::default()
    }

    /// The callback: mark only. Never carries anything about the event.
    pub fn mark(&self) {
        self.marks.fetch_add(1, Ordering::Relaxed);
        if self.burst.fetch_add(1, Ordering::Relaxed) == 0 {
            self.marked_at.store(clock::process_ms(), Ordering::Relaxed);
        }
        self.pending.store(true, Ordering::Release);
    }

    /// The reader: true once per burst.
    pub fn take(&self) -> bool {
        self.pending.swap(false, Ordering::Acquire)
    }

    /// The reader: one coalesced mark per burst, with when it started and
    /// how many events it held. None when nothing is pending.
    pub fn take_mark(&self) -> Option<RefreshMark> {
        if !self.take() {
            return None;
        }
        Some(RefreshMark {
            at_ms: self.marked_at.load(Ordering::Relaxed),
            marks: self.burst.swap(0, Ordering::Relaxed),
        })
    }

    /// How many events marked since the start (diagnostics only).
    pub fn marks(&self) -> u64 {
        self.marks.load(Ordering::Relaxed)
    }
}

#[cfg(windows)]
pub use windows_events::WinEvents;

/// Win32 out-of-context window event hooks on a dedicated message-pump
/// thread. The UIA client's AddFocusChangedEventHandler blocks forever on a
/// session worker thread that has no message loop (verified on this machine
/// for both classic Win32 dialogs and modern apps), which used to stall the
/// first Private-mode table read; a WinEvent hook thread gives the same
/// refresh marks without ever crossing the session worker.
#[cfg(windows)]
mod windows_events {
    use super::{PendingRefresh, concerns};
    use std::cell::RefCell;
    use std::sync::Arc;
    use std::sync::mpsc;
    use std::time::Duration;
    use windows::Win32::Foundation::{HWND, LPARAM, WPARAM};
    use windows::Win32::System::Threading::GetCurrentThreadId;
    use windows::Win32::UI::Accessibility::{
        HWINEVENTHOOK, IUIAutomation, SetWinEventHook, UnhookWinEvent,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        DispatchMessageW, GetMessageW, MSG, PostThreadMessageW, TranslateMessage, WINEVENT_OUTOFCONTEXT, WM_QUIT,
    };

    use crate::hooks::{self, Pumped};

    // EVENT_OBJECT_CREATE (0x8000) .. EVENT_OBJECT_NAMECHANGE (0x800C):
    // create/destroy/show/hide/reorder/focus/selection/state/location/name.
    // Value events (0x800E+) are never hooked, so field text can never travel
    // through an event; the callback only marks.
    const EVENT_OBJECT_CREATE: u32 = 0x8000;
    const EVENT_OBJECT_NAMECHANGE: u32 = 0x800C;

    thread_local! {
        static SINK: RefCell<Option<(u32, Arc<PendingRefresh>)>> = const { RefCell::new(None) };
    }

    unsafe extern "system" fn on_event(
        _hook: HWINEVENTHOOK,
        _event: u32,
        hwnd: HWND,
        _id_object: i32,
        _id_child: i32,
        _thread: u32,
        _time: u32,
    ) {
        if hwnd.0.is_null() {
            return;
        }
        let Some((target_pid, pending)) = SINK.with(|s| s.borrow().clone()) else {
            return;
        };
        // SAFETY: a plain pid query on a window handle; no element content.
        let pid = unsafe { windows::Win32::UI::WindowsAndMessaging::GetWindowThreadProcessId(hwnd, None) };
        if concerns(target_pid, pid as i32) {
            pending.mark();
        }
    }

    /// The registered hook thread of one target, stopped on drop.
    pub struct WinEvents {
        thread: u32,
    }

    impl WinEvents {
        /// Install the WinEvent hook on its own thread (with the message loop
        /// the hook needs). The UIA client passed by the caller is unused now
        /// but kept in the signature so the caller's wiring stays unchanged.
        pub fn start(
            _uia: &IUIAutomation,
            target_pid: u32,
            pending: Arc<PendingRefresh>,
        ) -> std::result::Result<WinEvents, String> {
            Self::start_for_pid(target_pid, pending)
        }

        /// Start the coalescing WinEvent hook for one target pid without
        /// needing a UIA client (used by the structured runtime's dirty hint).
        pub fn start_for_pid(
            target_pid: u32,
            pending: Arc<PendingRefresh>,
        ) -> std::result::Result<WinEvents, String> {
            let (ready_tx, ready_rx) = mpsc::channel::<std::result::Result<u32, String>>();
            std::thread::Builder::new()
                .name("freefall-uia-events".into())
                .spawn(move || {
                    SINK.with(|s| *s.borrow_mut() = Some((target_pid, pending)));
                    // SAFETY: hook installed and removed on the same thread,
                    // which runs the message loop the hook is delivered on.
                    let hook = unsafe {
                        SetWinEventHook(
                            EVENT_OBJECT_CREATE,
                            EVENT_OBJECT_NAMECHANGE,
                            None,
                            Some(on_event),
                            0,
                            0,
                            WINEVENT_OUTOFCONTEXT,
                        )
                    };
                    if hook.0.is_null() {
                        SINK.with(|s| *s.borrow_mut() = None);
                        let _ = ready_tx.send(Err("events: cannot install the window-event hook".into()));
                        return;
                    }
                    // SAFETY: plain query of the current thread id.
                    let thread = unsafe { GetCurrentThreadId() };
                    let _ = ready_tx.send(Ok(thread));
                    let mut msg = MSG::default();
                    loop {
                        // SAFETY: one message loop for the hook thread.
                        match hooks::pumped(unsafe { GetMessageW(&mut msg, None, 0, 0).0 }) {
                            Pumped::Message => unsafe {
                                let _ = TranslateMessage(&msg);
                                DispatchMessageW(&msg);
                            },
                            Pumped::Quit | Pumped::Failed => break,
                        }
                    }
                    // SAFETY: removing the hook this thread installed.
                    unsafe {
                        let _ = UnhookWinEvent(hook);
                    }
                    SINK.with(|s| *s.borrow_mut() = None);
                })
                .map_err(|e| format!("events: thread: {e}"))?;
            let thread = ready_rx
                .recv_timeout(Duration::from_secs(5))
                .map_err(|_| "events: hook thread did not start".to_string())??;
            Ok(WinEvents { thread })
        }

        /// Unregister. Idempotent; a target that is gone, a detach or an
        /// exit all come through here.
        pub fn stop(&mut self) {
            if self.thread != 0 {
                let thread = self.thread;
                self.thread = 0;
                // SAFETY: ends the hook thread's message loop; it unhooks itself.
                unsafe {
                    let _ = PostThreadMessageW(thread, WM_QUIT, WPARAM(0), LPARAM(0));
                }
            }
        }
    }

    impl Drop for WinEvents {
        fn drop(&mut self) {
            self.stop();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ten_marks_collapse_into_one_refresh() {
        let p = PendingRefresh::new();
        assert!(!p.take(), "nothing marked: nothing to read");
        for _ in 0..10 {
            p.mark();
        }
        assert!(p.take(), "a burst causes one refresh");
        assert!(!p.take(), "and only one");
        p.mark();
        assert!(p.take(), "the next event causes the next refresh");
        assert_eq!(p.marks(), 11);
    }

    #[test]
    fn the_marker_carries_nothing_but_counters_and_a_time() {
        // Destructured field by field: a payload added later fails to compile
        // here. Counters and a timestamp are not content.
        let PendingRefresh { pending, marks, marked_at, burst } = PendingRefresh::new();
        assert_eq!(std::mem::size_of::<AtomicBool>(), std::mem::size_of_val(&pending));
        assert_eq!(std::mem::size_of::<AtomicU64>(), std::mem::size_of_val(&marks));
        assert_eq!(std::mem::size_of::<AtomicU64>(), std::mem::size_of_val(&marked_at));
        assert_eq!(std::mem::size_of::<AtomicU64>(), std::mem::size_of_val(&burst));
        let _ = (pending, marks, marked_at, burst);
    }

    #[test]
    fn a_burst_reports_when_it_started_and_how_big_it_was() {
        let p = PendingRefresh::new();
        assert!(p.take_mark().is_none(), "nothing marked");
        for _ in 0..10 {
            p.mark();
        }
        let burst = p.take_mark().expect("a burst is pending");
        assert!(burst.at_ms > 0, "the burst carries its start time");
        assert_eq!(burst.marks, 10, "ten events are one mark");
        assert!(p.take_mark().is_none(), "and only one");
        assert_eq!(p.marks(), 10);
        p.mark();
        assert_eq!(p.take_mark().unwrap().marks, 1, "the next burst starts over");
        assert_eq!(p.marks(), 11);
    }

    #[test]
    fn only_the_process_id_is_cached_and_value_is_never_subscribed() {
        assert_eq!(CACHE, [property::PROCESS_ID]);
        for id in PROPERTY_EVENTS.iter().chain(PROPERTY_EVENTS_OLD.iter()) {
            assert_ne!(*id, 30045, "Value");
            assert_ne!(*id, 30093, "LegacyIAccessibleValue");
        }
        assert!(PROPERTY_EVENTS.contains(&property::IS_DIALOG));
        assert!(!PROPERTY_EVENTS_OLD.contains(&property::IS_DIALOG));
    }

    #[test]
    fn only_the_targets_own_process_concerns_it() {
        assert!(concerns(4242, 4242));
        assert!(!concerns(4242, 4243));
        assert!(!concerns(4242, -1));
        assert!(!concerns(0, 0), "no pid bound: nothing is the target");
    }
}
