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

#[cfg(windows)]
mod windows_events {
    use super::{CACHE, PROPERTY_EVENTS, PROPERTY_EVENTS_OLD, PendingRefresh, concerns};
    use std::sync::Arc;
    use windows::core::implement;
    use windows::core::{Ref, Result};
    use windows::Win32::System::Variant::VARIANT;
    use windows::Win32::UI::Accessibility::{
        IUIAutomation, IUIAutomationCacheRequest, IUIAutomationElement, IUIAutomationEventHandler,
        IUIAutomationEventHandler_Impl, IUIAutomationFocusChangedEventHandler,
        IUIAutomationFocusChangedEventHandler_Impl, IUIAutomationPropertyChangedEventHandler,
        IUIAutomationPropertyChangedEventHandler_Impl, TreeScope_Element, TreeScope_Subtree, UIA_EVENT_ID,
        UIA_PROPERTY_ID, UIA_StructureChangedEventId,
    };

    /// One agile object for the three handler interfaces: one thing to keep
    /// alive, one thing to remove.
    #[implement(
        IUIAutomationFocusChangedEventHandler,
        IUIAutomationEventHandler,
        IUIAutomationPropertyChangedEventHandler
    )]
    #[derive(Clone)]
    struct Handler {
        target_pid: u32,
        pending: Arc<PendingRefresh>,
    }

    impl Handler {
        /// The whole callback: is this the target's process? Then mark.
        fn note(&self, element: Option<IUIAutomationElement>) {
            let Some(e) = element else { return };
            // SAFETY: a cached read of ProcessId, the only property the
            // event cache request holds, on this thread's element.
            match unsafe { e.CachedProcessId() } {
                Ok(pid) if concerns(self.target_pid, pid) => self.pending.mark(),
                _ => {}
            }
        }
    }

    impl IUIAutomationFocusChangedEventHandler_Impl for Handler_Impl {
        fn HandleFocusChangedEvent(&self, sender: Ref<'_, IUIAutomationElement>) -> Result<()> {
            self.note(sender.as_ref().cloned());
            Ok(())
        }
    }

    impl IUIAutomationEventHandler_Impl for Handler_Impl {
        fn HandleAutomationEvent(&self, sender: Ref<'_, IUIAutomationElement>, _eventid: UIA_EVENT_ID) -> Result<()> {
            self.note(sender.as_ref().cloned());
            Ok(())
        }
    }

    impl IUIAutomationPropertyChangedEventHandler_Impl for Handler_Impl {
        fn HandlePropertyChangedEvent(
            &self,
            sender: Ref<'_, IUIAutomationElement>,
            _propertyid: UIA_PROPERTY_ID,
            _newvalue: &VARIANT,
        ) -> Result<()> {
            // The new value is left unread whatever the property is.
            self.note(sender.as_ref().cloned());
            Ok(())
        }
    }

    /// The registered handlers of one target, removed on `stop` or drop.
    pub struct WinEvents {
        uia: IUIAutomation,
        /// Kept alive for the handlers that were registered with it.
        _cache: IUIAutomationCacheRequest,
        root: IUIAutomationElement,
        focus: IUIAutomationFocusChangedEventHandler,
        structure: IUIAutomationEventHandler,
        properties: IUIAutomationPropertyChangedEventHandler,
        live: bool,
    }

    impl WinEvents {
        /// Register on the desktop root (so windows the target opens later
        /// are covered), filtered by pid in the callback. An older system
        /// that refuses IsDialog gets the list without it.
        pub fn start(
            uia: &IUIAutomation,
            target_pid: u32,
            pending: Arc<PendingRefresh>,
        ) -> std::result::Result<WinEvents, String> {
            let handler = Handler { target_pid, pending };
            let focus: IUIAutomationFocusChangedEventHandler = handler.clone().into();
            let structure: IUIAutomationEventHandler = handler.clone().into();
            let properties: IUIAutomationPropertyChangedEventHandler = handler.clone().into();
            // SAFETY: UIA calls on this thread's client; COM is initialized by win::init.
            let (cache, root) = unsafe {
                let cache = uia.CreateCacheRequest().map_err(|e| format!("events: cache request: {e}"))?;
                for id in CACHE {
                    cache.AddProperty(UIA_PROPERTY_ID(id)).map_err(|e| format!("events: cache property: {e}"))?;
                }
                cache.SetTreeScope(TreeScope_Element).map_err(|e| format!("events: tree scope: {e}"))?;
                let root = uia.GetRootElement().map_err(|e| format!("events: root element: {e}"))?;
                (cache, root)
            };
            unsafe {
                uia.AddFocusChangedEventHandler(&cache, &focus)
                    .map_err(|e| format!("events: focus handler: {e}"))?;
                uia.AddAutomationEventHandler(UIA_StructureChangedEventId, &root, TreeScope_Subtree, &cache, &structure)
                    .map_err(|e| format!("events: structure handler: {e}"))?;
                let props: Vec<UIA_PROPERTY_ID> = PROPERTY_EVENTS.iter().map(|id| UIA_PROPERTY_ID(*id)).collect();
                let added = uia.AddPropertyChangedEventHandlerNativeArray(&root, TreeScope_Subtree, &cache, &properties, &props);
                if added.is_err() {
                    let props: Vec<UIA_PROPERTY_ID> = PROPERTY_EVENTS_OLD.iter().map(|id| UIA_PROPERTY_ID(*id)).collect();
                    uia.AddPropertyChangedEventHandlerNativeArray(&root, TreeScope_Subtree, &cache, &properties, &props)
                        .map_err(|e| format!("events: property handler: {e}"))?;
                }
            }
            Ok(WinEvents {
                uia: uia.clone(),
                _cache: cache,
                root,
                focus,
                structure,
                properties,
                live: true,
            })
        }

        /// Unregister. Idempotent; a target that is gone, a detach or an
        /// exit all come through here.
        pub fn stop(&mut self) {
            if !self.live {
                return;
            }
            self.live = false;
            // SAFETY: removing the handlers this object added.
            unsafe {
                let _ = self.uia.RemoveFocusChangedEventHandler(&self.focus);
                let _ = self.uia.RemoveAutomationEventHandler(UIA_StructureChangedEventId, &self.root, &self.structure);
                let _ = self.uia.RemovePropertyChangedEventHandler(&self.root, &self.properties);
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
