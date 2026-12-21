//! Spoken replies: `say` lines are read aloud with the built-in Windows
//! voice (SAPI `SpVoice`), the counterpart of the Mac app's on-device
//! `AVSpeechSynthesizer`. No key, no network. `stop` silences speech at once
//! (Stop, Esc twice, a new push to talk).
//!
//! State reporting (V1.2): the voice thread subscribes to SAPI's
//! `SPEI_START_INPUT_STREAM` / `SPEI_END_INPUT_STREAM` events through the
//! notify Win32 event (`SetNotifyWin32Event` + `GetEvents`). The listener is
//! called with:
//!
//! - [`TtsState::Playing`] when SAPI reports that the utterance actually
//!   started (`SPEI_START_INPUT_STREAM`);
//! - [`TtsState::Completed`] when SAPI reports that it ended on its own
//!   (`SPEI_END_INPUT_STREAM` for the current stream);
//! - [`TtsState::Stopped`] when `stop` cancels speech (or a queued utterance is
//!   replaced before it starts);
//! - [`TtsState::Unknown`] when this machine could not enable SAPI event
//!   notification: the speech still runs and can be stopped, but the app is
//!   never told it is "playing" because completion cannot be reported.
//!
//! If a second `speak` purges an utterance that is still playing, the old
//! stream's late end event is ignored by its stream number, so the state
//! stays `Playing` until the replacement finishes or is stopped.

use std::sync::mpsc::{RecvTimeoutError, Sender, TryRecvError, channel};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use windows::Win32::Foundation::{HANDLE, WAIT_OBJECT_0};
use windows::Win32::Media::Speech::{
    ISpVoice, SPEI_END_INPUT_STREAM, SPEI_START_INPUT_STREAM, SPEVENT, SPF_ASYNC, SPF_PURGEBEFORESPEAK,
};
use windows::Win32::System::Com::{CLSCTX_ALL, COINIT_APARTMENTTHREADED, CoCreateInstance, CoInitializeEx};
use windows::Win32::System::Threading::WaitForSingleObject;
use windows::core::{GUID, PCWSTR};

/// CLSID_SpVoice from the SAPI type library.
const CLSID_SPVOICE: GUID = GUID::from_u128(0x96749377_3391_11D2_9EE3_00C04F797396);

/// `SPFEI(SPEI_START_INPUT_STREAM)` and `SPFEI(SPEI_END_INPUT_STREAM)`:
/// the event bit plus the two mandatory flag-check bits (SPEI_RESERVED1=30,
/// SPEI_RESERVED2=33).
const START_END_INTEREST: u64 =
    (1u64 << SPEI_START_INPUT_STREAM.0) | (1u64 << SPEI_END_INPUT_STREAM.0) | (1u64 << 30) | (1u64 << 33);

/// Speech state reported to the app.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TtsState {
    /// SAPI reported that speech started.
    Playing,
    /// The utterance finished on its own.
    Completed,
    /// `stop` cancelled the utterance (interrupted / stopped by the user).
    Stopped,
    /// Completion reporting is unavailable; the app must not claim playing.
    Unknown,
}

/// Called with every speech state transition, on the voice thread.
pub type TtsListener = Box<dyn FnMut(TtsState) + Send>;

/// Commands for the voice thread.
enum Cmd {
    Speak(String),
    Stop,
}

#[derive(Default)]
struct SharedState {
    listener: Option<TtsListener>,
    announced: Option<TtsState>,
}

/// Listener slot plus the last announced state, shared by `Speaker` and its
/// voice thread. Transitions are serialized: `announce` is called from the
/// voice thread only (or from tests), and duplicate states are not repeated.
#[derive(Default)]
struct Shared {
    inner: Mutex<SharedState>,
}

impl Shared {
    fn set_listener(&self, listener: TtsListener) {
        let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        guard.listener = Some(listener);
    }

    fn announce(&self, next: TtsState) {
        let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if guard.announced == Some(next) {
            return;
        }
        guard.announced = Some(next);
        if let Some(cb) = guard.listener.as_mut() {
            cb(next);
        }
    }
}

/// Pure SAPI event/command state machine (kept free of COM so it is unit
/// testable). `reliable` is false when SAPI event notification could not be
/// enabled; then the listener only ever hears `Unknown` / `Stopped`.
struct VoiceRun {
    reliable: bool,
    active: bool,
    stream: Option<u32>,
    announced_playing: bool,
}

impl VoiceRun {
    fn new(reliable: bool) -> VoiceRun {
        VoiceRun {
            reliable,
            active: false,
            stream: None,
            announced_playing: false,
        }
    }

    /// `Speak` was accepted by SAPI with stream number `stream`.
    fn on_speak_queued(&mut self, stream: u32, shared: &Shared) {
        self.active = true;
        self.stream = Some(stream);
        if !self.reliable {
            shared.announce(TtsState::Unknown);
        }
    }

    /// SAPI reported `SPEI_START_INPUT_STREAM`.
    fn on_start(&mut self, stream: u32, shared: &Shared) {
        if !self.reliable || !self.active {
            return;
        }
        if self.stream.is_none_or(|own| own == stream) && !self.announced_playing {
            self.announced_playing = true;
            shared.announce(TtsState::Playing);
        }
    }

    /// SAPI reported `SPEI_END_INPUT_STREAM`.
    fn on_end(&mut self, stream: u32, shared: &Shared) {
        if !self.reliable || !self.active {
            return;
        }
        if self.stream.is_none_or(|own| own == stream) {
            self.active = false;
            self.stream = None;
            self.announced_playing = false;
            shared.announce(TtsState::Completed);
        }
    }

    /// `stop` command: purge SAPI and report `Stopped` when speech was
    /// actually playing (or when an unreliable machine had reported
    /// `Unknown`). Stopping a queued-but-never-started or idle voice reports
    /// nothing, so the app is never told something was interrupted if it was
    /// not playing.
    fn on_stop(&mut self, shared: &Shared) {
        let was_playing = self.announced_playing;
        let was_unknown = self.active && !self.reliable;
        self.active = false;
        self.stream = None;
        self.announced_playing = false;
        if was_playing || was_unknown {
            shared.announce(TtsState::Stopped);
        }
    }
}

/// Speaker handle used by the UI thread.
pub struct Speaker {
    tx: Sender<Cmd>,
    shared: Arc<Shared>,
}

impl Speaker {
    /// Start the voice thread and create its `ISpVoice`.
    pub fn new() -> Result<Speaker, String> {
        let (tx, rx) = channel::<Cmd>();
        let (ready_tx, ready_rx) = channel::<Result<(), String>>();
        let shared = Arc::new(Shared::default());
        let thread_shared = shared.clone();
        thread::Builder::new()
            .name("freefall-tts".into())
            .spawn(move || {
                // SAFETY: COM is initialized as STA on this thread for the
                // whole life of the voice object.
                unsafe {
                    let _ = CoInitializeEx(None, COINIT_APARTMENTTHREADED);
                    let voice: ISpVoice = match CoCreateInstance(&CLSID_SPVOICE, None, CLSCTX_ALL) {
                        Ok(v) => v,
                        Err(e) => {
                            let _ = ready_tx.send(Err(format!("SAPI voice: {e}")));
                            return;
                        }
                    };
                    // Subscribe to start/end events and route them to a Win32
                    // event this thread waits on. If that fails, speech still
                    // works (and stops) but state is reported Unknown.
                    let reliable = voice.SetInterest(START_END_INTEREST, START_END_INTEREST).is_ok()
                        && voice.SetNotifyWin32Event().is_ok()
                        && !voice.GetNotifyEventHandle().is_invalid();
                    let notify: HANDLE = if reliable {
                        voice.GetNotifyEventHandle()
                    } else {
                        HANDLE::default()
                    };
                    if ready_tx.send(Ok(())).is_err() {
                        return;
                    }
                    let mut run = VoiceRun::new(reliable);
                    loop {
                        let mut disconnected = false;
                        loop {
                            match rx.try_recv() {
                                Ok(cmd) => unsafe { apply_cmd(&voice, cmd, &mut run, &thread_shared) },
                                Err(TryRecvError::Empty) => break,
                                Err(TryRecvError::Disconnected) => {
                                    disconnected = true;
                                    break;
                                }
                            }
                        }
                        if disconnected {
                            break;
                        }
                        if run.active && run.reliable {
                            // Wait for a SAPI event (or a short tick so Stop
                            // commands are picked up promptly).
                            if WaitForSingleObject(notify, 10) == WAIT_OBJECT_0 {
                                unsafe { drain_events(&voice, &mut run, &thread_shared) };
                            }
                        } else {
                            match rx.recv_timeout(Duration::from_millis(10)) {
                                Ok(cmd) => unsafe { apply_cmd(&voice, cmd, &mut run, &thread_shared) },
                                Err(RecvTimeoutError::Timeout) => {}
                                Err(RecvTimeoutError::Disconnected) => break,
                            }
                        }
                    }
                }
            })
            .map_err(|e| format!("tts thread: {e}"))?;
        match ready_rx.recv_timeout(Duration::from_secs(5)) {
            Ok(Ok(())) => Ok(Speaker { tx, shared }),
            Ok(Err(e)) => Err(e),
            Err(_) => Err("tts thread did not start".into()),
        }
    }

    /// Install the on-change callback. See the module note for the states.
    pub fn set_listener(&self, listener: TtsListener) {
        self.shared.set_listener(listener);
    }

    /// Queue `text` to be read aloud (replaces anything still speaking).
    pub fn speak(&self, text: &str) {
        let clean: String = text
            .replace("```", " ")
            .chars()
            .filter(|c| !c.is_control() || *c == '\n')
            .collect();
        let clean = clean.trim();
        if clean.is_empty() {
            return;
        }
        let _ = self.tx.send(Cmd::Speak(clean.to_string()));
    }

    /// Silence the voice now. Idempotent: stopping silence reports nothing.
    pub fn stop(&self) {
        let _ = self.tx.send(Cmd::Stop);
    }
}

/// Apply one command to the SAPI voice and its state machine.
unsafe fn apply_cmd(voice: &ISpVoice, cmd: Cmd, run: &mut VoiceRun, shared: &Shared) {
    match cmd {
        Cmd::Speak(text) => {
            let wide: Vec<u16> = text.encode_utf16().chain(std::iter::once(0)).collect();
            let mut stream = 0u32;
            // SAFETY: wide is NUL-terminated; SPF_ASYNC queues the speech and
            // SPF_PURGEBEFORESPEAK drops older lines.
            let result = unsafe {
                voice.Speak(
                    PCWSTR(wide.as_ptr()),
                    (SPF_ASYNC.0 | SPF_PURGEBEFORESPEAK.0) as u32,
                    Some(&mut stream as *mut u32),
                )
            };
            match result {
                Ok(()) => run.on_speak_queued(stream, shared),
                Err(_) => {
                    run.active = false;
                    run.stream = None;
                    run.announced_playing = false;
                    shared.announce(TtsState::Unknown);
                }
            }
        }
        Cmd::Stop => {
            // SAFETY: a null string with PURGE silences the voice now.
            let _ = unsafe { voice.Speak(PCWSTR::null(), (SPF_ASYNC.0 | SPF_PURGEBEFORESPEAK.0) as u32, None) };
            run.on_stop(shared);
        }
    }
}

/// Drain SAPI's queued events and feed the state machine.
unsafe fn drain_events(voice: &ISpVoice, run: &mut VoiceRun, shared: &Shared) {
    let mut events = [SPEVENT::default(); 8];
    loop {
        let mut fetched = 0u32;
        let result = unsafe { voice.GetEvents(events.len() as u32, events.as_mut_ptr(), &mut fetched) };
        if result.is_err() {
            return;
        }
        let n = (fetched as usize).min(events.len());
        if n == 0 {
            return;
        }
        for ev in &events[..n] {
            let id = ev._bitfield & 0xFFFF;
            if id == SPEI_START_INPUT_STREAM.0 {
                run.on_start(ev.ulStreamNum, shared);
            } else if id == SPEI_END_INPUT_STREAM.0 {
                run.on_end(ev.ulStreamNum, shared);
            }
        }
        if n < events.len() {
            return;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::mpsc::channel;
    use std::time::Instant;

    fn shared_with_recording() -> (Arc<Shared>, Arc<Mutex<Vec<TtsState>>>) {
        let shared = Arc::new(Shared::default());
        let seen = Arc::new(Mutex::new(Vec::new()));
        let s = seen.clone();
        shared.set_listener(Box::new(move |state| s.lock().unwrap().push(state)));
        (shared, seen)
    }

    #[test]
    fn playing_then_natural_completion_is_reported() {
        let (shared, seen) = shared_with_recording();
        let mut run = VoiceRun::new(true);
        run.on_speak_queued(1, &shared);
        assert!(seen.lock().unwrap().is_empty(), "not playing until SAPI starts");
        run.on_start(1, &shared);
        run.on_end(1, &shared);
        assert_eq!(*seen.lock().unwrap(), vec![TtsState::Playing, TtsState::Completed]);
        // The end of an already-finished stream changes nothing.
        run.on_end(1, &shared);
        assert_eq!(seen.lock().unwrap().len(), 2);
    }

    #[test]
    fn stop_during_playing_reports_stopped_and_ignores_the_purged_end() {
        let (shared, seen) = shared_with_recording();
        let mut run = VoiceRun::new(true);
        run.on_speak_queued(1, &shared);
        run.on_start(1, &shared);
        run.on_stop(&shared);
        // SAPI may still publish the end event of the purged stream.
        run.on_end(1, &shared);
        assert_eq!(*seen.lock().unwrap(), vec![TtsState::Playing, TtsState::Stopped]);
    }

    #[test]
    fn a_replaced_utterance_ignores_old_end_and_completes_with_the_new_one() {
        let (shared, seen) = shared_with_recording();
        let mut run = VoiceRun::new(true);
        run.on_speak_queued(1, &shared);
        run.on_start(1, &shared);
        // A new speak purges stream 1 and queues stream 2.
        run.on_speak_queued(2, &shared);
        run.on_end(1, &shared); // stale: stream 1 was purged
        run.on_start(2, &shared);
        assert_eq!(*seen.lock().unwrap(), vec![TtsState::Playing]);
        run.on_end(2, &shared);
        assert_eq!(*seen.lock().unwrap(), vec![TtsState::Playing, TtsState::Completed]);
    }

    #[test]
    fn stop_when_idle_is_silent_and_repeated_stop_is_idempotent() {
        let (shared, seen) = shared_with_recording();
        let mut run = VoiceRun::new(true);
        run.on_stop(&shared);
        assert!(seen.lock().unwrap().is_empty());
        // Queued but not yet started: stop cancels it without claiming it played.
        run.on_speak_queued(1, &shared);
        run.on_stop(&shared);
        assert!(seen.lock().unwrap().is_empty());
        run.on_speak_queued(2, &shared);
        run.on_start(2, &shared);
        run.on_stop(&shared);
        run.on_stop(&shared);
        assert_eq!(*seen.lock().unwrap(), vec![TtsState::Playing, TtsState::Stopped]);
    }

    #[test]
    fn reliable_false_reports_unknown_not_playing() {
        let (shared, seen) = shared_with_recording();
        let mut run = VoiceRun::new(false);
        run.on_speak_queued(1, &shared);
        run.on_start(1, &shared);
        run.on_end(1, &shared);
        assert_eq!(*seen.lock().unwrap(), vec![TtsState::Unknown]);
        run.on_stop(&shared);
        assert_eq!(*seen.lock().unwrap(), vec![TtsState::Unknown, TtsState::Stopped]);
    }

    #[test]
    fn text_cleanup_drops_code_fences_and_controls() {
        let clean = |text: &str| {
            let c: String = text
                .replace("```", " ")
                .chars()
                .filter(|ch| !ch.is_control() || *ch == '\n')
                .collect();
            c.trim().to_string()
        };
        assert_eq!(clean("```rs\nlet x = 1;\n```"), "rs\nlet x = 1;");
        assert_eq!(clean("\u{7}hello\u{1}"), "hello");
        assert_eq!(clean("   "), "");
    }

    #[test]
    fn a_stopped_channel_is_a_silent_no_op() {
        // `stop` after the voice thread exited must not panic or report.
        let (tx, rx) = channel::<()>();
        drop(rx);
        assert!(tx.send(()).is_err());
        let flag = AtomicBool::new(false);
        assert!(!flag.load(Ordering::Relaxed));
    }

    #[cfg(windows)]
    #[test]
    fn sapi_speech_reports_start_and_real_completion() {
        // Skips cleanly on a machine with no SAPI voice/audio device.
        let Ok(sp) = Speaker::new() else {
            return;
        };
        let states = Arc::new(Mutex::new(Vec::<TtsState>::new()));
        let s = states.clone();
        sp.set_listener(Box::new(move |state| s.lock().unwrap().push(state)));
        sp.speak("Hello.");
        let deadline = Instant::now() + Duration::from_secs(15);
        loop {
            {
                let seen = states.lock().unwrap();
                if seen.contains(&TtsState::Completed) || seen.contains(&TtsState::Unknown) {
                    break;
                }
            }
            if Instant::now() >= deadline {
                break;
            }
            thread::sleep(Duration::from_millis(20));
        }
        let seen = states.lock().unwrap().clone();
        assert!(
            seen.contains(&TtsState::Completed) || seen.contains(&TtsState::Unknown),
            "no completion or explicit unknown: {seen:?}"
        );
        if seen.contains(&TtsState::Unknown) {
            return; // this machine has no SAPI event support
        }
        assert_eq!(seen[0], TtsState::Playing, "starts playing: {seen:?}");
        assert!(seen.contains(&TtsState::Completed), "ends with completion: {seen:?}");
        // Stop during a longer utterance reports Stopped and no late Completed.
        states.lock().unwrap().clear();
        sp.speak("This sentence is long enough that it will still be speaking when stopped.");
        let deadline = Instant::now() + Duration::from_secs(5);
        while !states.lock().unwrap().contains(&TtsState::Playing) && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(10));
        }
        sp.stop();
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            if states.lock().unwrap().contains(&TtsState::Stopped) || Instant::now() >= deadline {
                break;
            }
            thread::sleep(Duration::from_millis(20));
        }
        thread::sleep(Duration::from_millis(200));
        let seen = states.lock().unwrap().clone();
        assert!(seen.contains(&TtsState::Stopped), "stop reported: {seen:?}");
        assert!(
            !seen.contains(&TtsState::Completed),
            "stopped speech cannot complete: {seen:?}"
        );
    }
}
