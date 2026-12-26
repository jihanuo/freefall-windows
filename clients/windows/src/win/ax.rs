//! UI Automation on the bound target only: ElementFromHandleBuildCache on each
//! of the target's top-level windows with one cache request (control view,
//! subtree), then `uia::to_ax`. Field values are read afterwards for plain
//! text fields only; a password field, and anything under one, is never read.
//! What is scrolled or collapsed out of view is not kept (`uia::read_subtree`).
//!
//! A Store app is read from its CoreWindow (winlist::owner), never from the
//! frame host that draws every Store app.
//!
//! Acting never touches the pointer: InvokePattern, TogglePattern,
//! SelectionItemPattern, ExpandCollapsePattern, ValuePattern.SetValue and
//! SetFocus on the element the session picked from the table, and as the last
//! press choice LegacyIAccessible DoDefaultAction (classic Win32 controls with
//! none of those patterns). One action is chosen in `uia::plan_act`; never a
//! password field.

use freefall_client_core::backend::{Accessibility, AxAction, RefreshMark};
use freefall_client_core::privacy::{AxNode, TargetBinding};
use freefall_client_core::protocol::AxElement;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, IUIAutomation, IUIAutomationCacheRequest, IUIAutomationElement, IUIAutomationExpandCollapsePattern,
    IUIAutomationInvokePattern, IUIAutomationLegacyIAccessiblePattern, IUIAutomationSelectionItemPattern,
    IUIAutomationTogglePattern, IUIAutomationValuePattern, TreeScope_Subtree, UIA_AutomationIdPropertyId,
    UIA_BoundingRectanglePropertyId, UIA_ClassNamePropertyId, UIA_ControlTypePropertyId, UIA_ExpandCollapsePatternId,
    UIA_HasKeyboardFocusPropertyId, UIA_HelpTextPropertyId, UIA_InvokePatternId, UIA_IsDialogPropertyId,
    UIA_IsEnabledPropertyId, UIA_IsOffscreenPropertyId, UIA_IsPasswordPropertyId, UIA_LegacyIAccessiblePatternId,
    UIA_NamePropertyId, UIA_NativeWindowHandlePropertyId, UIA_PROPERTY_ID, UIA_ProcessIdPropertyId,
    UIA_SelectionItemPatternId, UIA_TogglePatternId, UIA_ValuePatternId, UIA_WindowIsModalPropertyId,
};
use windows::core::BSTR;

use std::sync::Arc;
use std::sync::mpsc::{self, RecvTimeoutError, Sender};
use std::time::Duration;

use super::probe;
use crate::events::{PendingRefresh, WinEvents};
use crate::uia::{self, Patterns, UiaAct, UiaElement, property};
use crate::winlist;

// The pure module's ids are the SDK's: checked when this compiles for Windows.
const _: () = {
    assert!(UIA_BoundingRectanglePropertyId.0 == property::BOUNDING_RECTANGLE);
    assert!(UIA_ProcessIdPropertyId.0 == property::PROCESS_ID);
    assert!(UIA_ControlTypePropertyId.0 == property::CONTROL_TYPE);
    assert!(UIA_NamePropertyId.0 == property::NAME);
    assert!(UIA_IsEnabledPropertyId.0 == property::IS_ENABLED);
    assert!(UIA_AutomationIdPropertyId.0 == property::AUTOMATION_ID);
    assert!(UIA_HelpTextPropertyId.0 == property::HELP_TEXT);
    assert!(UIA_IsPasswordPropertyId.0 == property::IS_PASSWORD);
    assert!(UIA_ClassNamePropertyId.0 == property::CLASS_NAME);
    assert!(UIA_WindowIsModalPropertyId.0 == property::WINDOW_IS_MODAL);
    assert!(UIA_IsDialogPropertyId.0 == property::IS_DIALOG);
    assert!(UIA_HasKeyboardFocusPropertyId.0 == property::HAS_KEYBOARD_FOCUS);
    assert!(UIA_NativeWindowHandlePropertyId.0 == property::NATIVE_WINDOW_HANDLE);
    assert!(UIA_IsOffscreenPropertyId.0 == property::IS_OFFSCREEN);
};

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("uia: {what}: {e}")
}

/// A cached boolean property; false when it is not cached, not supported or
/// not a boolean.
unsafe fn cached_bool(e: &IUIAutomationElement, id: i32) -> bool {
    // SAFETY: a cached read on an element from this thread's UIA client.
    unsafe { e.GetCachedPropertyValue(UIA_PROPERTY_ID(id)) }
        .ok()
        .and_then(|v| bool::try_from(&v).ok())
        .unwrap_or(false)
}

/// A cached element of the target, as `uia::read_subtree` walks it, with
/// the target's focus window (`input::focus_window`, 0 when unknown).
struct CachedElement(IUIAutomationElement, isize);

impl uia::Cached for CachedElement {
    fn has_focus(&self) -> bool {
        // SAFETY: a cached read on an element from this thread's UIA client.
        let (focus, hwnd) = unsafe {
            (
                self.0.CachedHasKeyboardFocus().map(|b| b.as_bool()).unwrap_or(false),
                self.0.CachedNativeWindowHandle().map(|h| h.0 as isize).unwrap_or(0),
            )
        };
        focus || (self.1 != 0 && hwnd == self.1)
    }

    fn is_offscreen(&self) -> Option<bool> {
        // SAFETY: a cached read on an element from this thread's UIA client.
        unsafe { self.0.CachedIsOffscreen() }.ok().map(|b| b.as_bool())
    }

    fn is_password(&self) -> bool {
        // SAFETY: as above.
        unsafe { self.0.CachedIsPassword() }
            .map(|b| b.as_bool())
            .unwrap_or(true) // unknown: treat as secret
    }

    fn rect(&self) -> [i64; 4] {
        // SAFETY: as above.
        let r = unsafe { self.0.CachedBoundingRectangle() }.unwrap_or_default();
        [
            r.left as i64,
            r.top as i64,
            (r.right - r.left) as i64,
            (r.bottom - r.top) as i64,
        ]
    }

    fn children(&self) -> impl Iterator<Item = Self> {
        // SAFETY: as above; the list is the element's cached children.
        let list = unsafe { self.0.GetCachedChildren() }.ok();
        let n = list.as_ref().and_then(|l| unsafe { l.Length() }.ok()).unwrap_or(0);
        let focus = self.1;
        (0..n).filter_map(move |i| {
            unsafe { list.as_ref()?.GetElement(i) }
                .ok()
                .map(|c| CachedElement(c, focus))
        })
    }
}

/// Timeout for one accessibility read or action. A Windows 11 packaged app's
/// UIA provider can block inside a single COM call (observed with Notepad's
/// cached subtree); the call runs on a dedicated MTA thread so a hang never
/// blocks the session worker.
const UIA_TIMEOUT: Duration = Duration::from_millis(1500);

enum AxCmd {
    Tree {
        target: TargetBinding,
        region: [f64; 4],
        frame: [u32; 2],
        reply: Sender<Result<Vec<AxNode>, String>>,
    },
    Act {
        target: TargetBinding,
        element: AxElement,
        action: AxAction,
        reply: Sender<Result<&'static str, String>>,
    },
}

struct AxHelper {
    tx: Sender<AxCmd>,
    /// The target whose call is still blocked on this helper thread. A call
    /// for another target replaces the stuck thread, so one app's hanging
    /// provider never disables accessibility for the rest of the desktop.
    hung_for: Option<TargetBinding>,
}

/// The UIA helper thread's owner: all COM calls happen on its own thread.
pub struct WinAx {
    background: bool,
    helper: Option<AxHelper>,
    pending: Arc<PendingRefresh>,
}

impl WinAx {
    pub fn new(background: bool) -> Result<WinAx, String> {
        let pending = Arc::new(PendingRefresh::new());
        let helper = Self::spawn(background, &pending)?;
        Ok(WinAx {
            background,
            helper: Some(helper),
            pending,
        })
    }

    fn spawn(background: bool, pending: &Arc<PendingRefresh>) -> Result<AxHelper, String> {
        let pending_worker = Arc::clone(pending);
        let (tx, rx) = mpsc::channel::<AxCmd>();
        let (ready_tx, ready_rx) = mpsc::channel::<Result<(), String>>();
        std::thread::Builder::new()
            .name("freefall-uia".into())
            .spawn(move || {
                // SAFETY: COM is initialized on this helper thread before any
                // UIA object is created; failure only means UIA is unavailable.
                let _ = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
                let mut worker = match AxWorker::new_with_pending(background, pending_worker) {
                    Ok(w) => {
                        let _ = ready_tx.send(Ok(()));
                        w
                    }
                    Err(e) => {
                        let _ = ready_tx.send(Err(e));
                        return;
                    }
                };
                while let Ok(cmd) = rx.recv() {
                    match cmd {
                        AxCmd::Tree {
                            target,
                            region,
                            frame,
                            reply,
                        } => {
                            let _ = reply.send(worker.tree(target, region, frame));
                        }
                        AxCmd::Act {
                            target,
                            element,
                            action,
                            reply,
                        } => {
                            let _ = reply.send(worker.act(target, &element, &action));
                        }
                    }
                }
            })
            .map_err(|e| format!("uia: thread: {e}"))?;
        ready_rx
            .recv_timeout(Duration::from_secs(5))
            .map_err(|_| "uia: helper did not start".to_string())??;
        Ok(AxHelper { tx, hung_for: None })
    }

    fn call<T>(
        &mut self,
        target: TargetBinding,
        make: impl FnOnce(Sender<Result<T, String>>) -> AxCmd,
    ) -> Result<T, String> {
        let replace = match &self.helper {
            None => true,
            Some(h) if h.hung_for == Some(target) => {
                return Err("uia: unavailable (the app's accessibility tree stopped answering)".into());
            }
            Some(h) => h.hung_for.is_some(),
        };
        if replace {
            self.helper = Some(Self::spawn(self.background, &self.pending)?);
        }
        let helper = self.helper.as_ref().expect("helper was just spawned");
        let (reply_tx, reply_rx) = mpsc::channel();
        if helper.tx.send(make(reply_tx)).is_err() {
            self.helper = None;
            return Err("uia: helper stopped".into());
        }
        match reply_rx.recv_timeout(UIA_TIMEOUT) {
            Ok(result) => result,
            Err(RecvTimeoutError::Timeout) => {
                if let Some(h) = &mut self.helper {
                    h.hung_for = Some(target);
                }
                Err("uia: timed out waiting for the app's accessibility tree".into())
            }
            Err(RecvTimeoutError::Disconnected) => {
                if let Some(h) = &mut self.helper {
                    h.hung_for = Some(target);
                }
                Err("uia: helper stopped".into())
            }
        }
    }
}

struct AxWorker {
    /// Background mode (#747): focus-stealing UIA actions are refused.
    background: bool,
    uia: IUIAutomation,
    cache: IUIAutomationCacheRequest,
    /// Live elements of the last read, indexed by `UiaElement::handle`.
    store: Vec<IUIAutomationElement>,
    last: Vec<UiaElement>,
    /// UIA events of the target mark here; the session's refresh driver
    /// (`Client::refresh_tick`) takes the mark and starts a read. A read that
    /// itself is triggered by the event clears nothing: an event arriving
    /// mid-read stays marked for the next one.
    pending: Arc<PendingRefresh>,
    /// Registered while the target has a window; off when it has none.
    events: Option<WinEvents>,
    /// Set when registering failed, so a broken provider is not asked again
    /// on every frame.
    events_failed: bool,
}

impl AxWorker {
    fn new_with_pending(background: bool, pending: Arc<PendingRefresh>) -> Result<AxWorker, String> {
        // SAFETY: COM is initialized (MTA) on the helper thread before this.
        unsafe {
            let uia: IUIAutomation =
                CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).map_err(err("CUIAutomation"))?;
            let cache = uia.CreateCacheRequest().map_err(err("cache request"))?;
            for id in property::CACHED {
                cache.AddProperty(UIA_PROPERTY_ID(id)).map_err(err("cache property"))?;
            }
            for id in property::DIALOG {
                // An older system refuses IsDialog: the others still tell a dialog.
                let _ = cache.AddProperty(UIA_PROPERTY_ID(id));
            }
            cache.SetTreeScope(TreeScope_Subtree).map_err(err("tree scope"))?;
            cache
                .SetTreeFilter(&uia.ControlViewCondition().map_err(err("control view"))?)
                .map_err(err("tree filter"))?;
            Ok(AxWorker {
                background,
                uia,
                cache,
                store: Vec::new(),
                last: Vec::new(),
                pending,
                events: None,
                events_failed: false,
            })
        }
    }

    /// One cached element to the pure struct; its value read only when allowed.
    fn read(&mut self, e: &CachedElement, under_password: bool) -> UiaElement {
        let (is_password, rect) = (uia::Cached::is_password(e), uia::Cached::rect(e));
        let e = &e.0;
        // SAFETY: cached reads on an element from this thread's UIA client.
        unsafe {
            let control_type = e.CachedControlType().map(|c| c.0).unwrap_or(0); // unknown: "group", never listed as a control
            let mut out = UiaElement {
                handle: self.store.len(),
                control_type,
                name: e.CachedName().map(|s| s.to_string()).unwrap_or_default(),
                automation_id: e.CachedAutomationId().map(|s| s.to_string()).unwrap_or_default(),
                help_text: e.CachedHelpText().map(|s| s.to_string()).unwrap_or_default(),
                is_enabled: e.CachedIsEnabled().map(|b| b.as_bool()).unwrap_or(false),
                is_password,
                has_keyboard_focus: e.CachedHasKeyboardFocus().map(|b| b.as_bool()).unwrap_or(false),
                native_window: e.CachedNativeWindowHandle().map(|h| h.0 as isize).unwrap_or(0),
                process_id: e.CachedProcessId().unwrap_or(0) as u32,
                class_name: e.CachedClassName().map(|s| s.to_string()).unwrap_or_default(),
                is_dialog: cached_bool(e, property::IS_DIALOG),
                is_modal: cached_bool(e, property::WINDOW_IS_MODAL),
                // Screen rect for now; mapped to frame pixels by `tree`.
                rect,
                ..Default::default()
            };
            self.store.push(e.clone());
            if uia::reads_value(control_type, is_password, under_password)
                && let Ok(p) = e.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                && let Ok(v) = p.CurrentValue()
            {
                out.value = Some(uia::clip_value(&v.to_string()));
            }
            out
        }
    }

    fn patterns(e: &IUIAutomationElement) -> Patterns {
        // SAFETY: pattern queries on a live element; failures mean "not supported".
        unsafe {
            Patterns {
                invoke: e
                    .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                    .is_ok(),
                toggle: e
                    .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                    .is_ok(),
                selection_item: e
                    .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                    .is_ok(),
                expand_collapse: e
                    .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                    .is_ok(),
                value: e
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .is_ok(),
                default_action: e
                    .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                    .and_then(|p| p.CurrentDefaultAction())
                    .is_ok_and(|a| !a.is_empty()),
            }
        }
    }
    /// Register the target's UIA events once it has a window. The events
    /// only mark; this method and the read below are what they wake.
    fn ensure_events(&mut self, target_pid: u32) {
        if self.events.is_some() || self.events_failed {
            return;
        }
        match WinEvents::start(&self.uia, target_pid, self.pending.clone()) {
            Ok(events) => self.events = Some(events),
            Err(_) => self.events_failed = true, // events are an accelerator: reads still work
        }
    }
}

fn map_rects(e: &mut UiaElement, region: [f64; 4], frame: [u32; 2]) {
    let r = e.rect;
    e.rect = uia::frame_rect([r[0] as f64, r[1] as f64, r[2] as f64, r[3] as f64], region, frame);
    for c in &mut e.children {
        map_rects(c, region, frame);
    }
}

impl Accessibility for WinAx {
    fn take_refresh_mark(&mut self) -> Option<RefreshMark> {
        self.pending.take_mark()
    }

    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.call(target, |reply| AxCmd::Tree {
            target,
            region,
            frame,
            reply,
        })
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        self.call(target, |reply| AxCmd::Act {
            target,
            element: element.clone(),
            action: action.clone(),
            reply,
        })
    }
}

impl Accessibility for AxWorker {
    /// Hand the session's refresh driver the target's coalesced event mark.
    /// One per burst; a tree read never consumes it, so an on-demand read
    /// (a query or an element action) does not hide a change from the driver.
    fn take_refresh_mark(&mut self) -> Option<RefreshMark> {
        self.pending.take_mark()
    }

    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.store.clear();
        self.last.clear();
        if probe::start_time(target.pid) != Some(target.start_time) {
            // The target is gone: its events come off too.
            self.events = None;
            return Err("uia: the target app exited".into());
        }
        // Only the target's own top-level windows: no other process is read.
        // File Explorer's desktop and taskbars are left out (winlist::ax_windows).
        let mut budget = uia::Budget::default();
        // Keys in Background go to the target's focus window even while
        // another app is in front (UIA then reports no keyboard focus).
        let focus = super::input::focus_window(target).map(|h| h.0 as isize).unwrap_or(0);
        let windows = probe::windows();
        let classes: Vec<(isize, String)> = winlist::paint_order(&windows, target)
            .into_iter()
            .rev()
            .map(|(hwnd, _)| (hwnd, probe::class_name(probe::hwnd(hwnd))))
            .collect();
        let classes: Vec<(isize, &str)> = classes.iter().map(|(h, c)| (*h, c.as_str())).collect();
        let mut read_any = false;
        for hwnd in winlist::ax_windows(&classes) {
            // A Store app is read from its CoreWindow: the frame around it
            // belongs to the frame host, and to_ax drops other processes' nodes.
            let (pid, root) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid {
                continue; // changed owner between the list and the read
            }
            read_any = true;
            // SAFETY: a window of the target, checked just above.
            let root = match unsafe { self.uia.ElementFromHandleBuildCache(probe::hwnd(root), &self.cache) } {
                Ok(r) => r,
                Err(_) => continue, // closed between the list and the read
            };
            let mut read = |e: &CachedElement, under_password| self.read(e, under_password);
            let root = CachedElement(root, focus);
            if let Some(mut e) = uia::read_subtree(&root, false, 0, None, &mut budget, &mut read) {
                map_rects(&mut e, region, frame);
                self.last.push(e);
            }
        }
        for e in &mut self.last {
            uia::mark_focus_window(e, focus);
        }
        // With a window the events are on; without one they are off, and go
        // on again when a window comes back.
        if read_any {
            self.ensure_events(target.pid);
        } else {
            self.events = None;
        }
        let start = probe::memo_start_time();
        Ok(self.last.iter().map(|e| uia::to_ax(e, &start)).collect())
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        let start = probe::memo_start_time();
        let found = uia::locate(&self.last, element, &start, target)
            .ok_or("stale_target")?
            .clone();
        let live = self.store.get(found.handle).ok_or("stale_target")?.clone();
        let mut e = found;
        e.patterns = Self::patterns(&live);
        // The current text, to append to (never read for a password field:
        // plan_act refuses those before anything is read or written).
        let current = if matches!(action, AxAction::Insert(_)) && !e.is_password {
            // SAFETY: ValuePattern on a live, non-password element of the target.
            unsafe {
                let p = live
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .ok();
                if let Some(p) = &p
                    && p.CurrentIsReadOnly().map(|b| b.as_bool()).unwrap_or(true)
                {
                    return Err("bad_command: the field is read-only".into());
                }
                p.and_then(|p| p.CurrentValue().ok()).map(|v| v.to_string())
            }
        } else {
            None
        };
        let act = uia::plan_act(&e, action, current.as_deref(), self.background)?;
        // SAFETY: pattern calls on a live element of the bound target.
        unsafe {
            match &act {
                UiaAct::Invoke => live
                    .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                    .and_then(|p| p.Invoke()),
                UiaAct::Toggle => live
                    .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                    .and_then(|p| p.Toggle()),
                UiaAct::Select => live
                    .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                    .and_then(|p| p.Select()),
                UiaAct::Expand => live
                    .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                    .and_then(|p| p.Expand()),
                UiaAct::DefaultAction => live
                    .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                    .and_then(|p| p.DoDefaultAction()),
                UiaAct::Focus => live.SetFocus(),
                UiaAct::SetValue(v) => live
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .and_then(|p| p.SetValue(&BSTR::from(v.as_str()))),
            }
        }
        .map_err(err("act"))?;
        Ok(act.via())
    }
}
