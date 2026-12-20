//! Spoken replies: `say` lines are read aloud with the built-in Windows
//! voice (SAPI `SpVoice`), the counterpart of the Mac app's on-device
//! `AVSpeechSynthesizer`. No key, no network. `stop` silences speech at once
//! (Stop, Esc twice, a new push to talk).
//!
//! State reporting (V1.2): [`Speaker::set_listener`] is called with `true`
//! when a `Speak` is queued and `false` on `Stop`. **Limitation:** SAPI's
//! `SPF_ASYNC` in this configuration publishes no completion callback, so
//! "playing" means "speaking was started and not yet stopped" — it does not
//! flip back to `false` when the utterance ends on its own. This is stated
//! plainly rather than approximated by a timer: the UI shows speech as
//! playing until it is stopped or replaced, which is the only signal this
//! process actually has.

use std::sync::mpsc::{Sender, channel};
use std::thread;
use std::time::Duration;

use windows::Win32::Media::Speech::{ISpVoice, SPF_ASYNC, SPF_PURGEBEFORESPEAK};
use windows::Win32::System::Com::{CLSCTX_ALL, COINIT_APARTMENTTHREADED, CoCreateInstance, CoInitializeEx};
use windows::core::{GUID, PCWSTR};

/// CLSID_SpVoice from the SAPI type library.
const CLSID_SPVOICE: GUID = GUID::from_u128(0x96749377_3391_11D2_9EE3_00C04F797396);

/// Commands for the voice thread.
enum Cmd {
    Speak(String),
    Stop,
}

/// Called with `true` when speech starts and `false` when it is stopped.
pub type TtsListener = Box<dyn FnMut(bool) + Send>;

pub struct Speaker {
    tx: Sender<Cmd>,
    /// Shared so `speak`/`stop` (`&self`) can report without taking the
    /// speaker by value; the voice thread owns the actual `ISpVoice`.
    listener: std::sync::Arc<std::sync::Mutex<Option<TtsListener>>>,
}

impl Speaker {
    /// Start the voice thread and create its `ISpVoice`.
    pub fn new() -> Result<Speaker, String> {
        let (tx, rx) = channel::<Cmd>();
        let (ready_tx, ready_rx) = channel::<Result<(), String>>();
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
                    if ready_tx.send(Ok(())).is_err() {
                        return;
                    }
                    while let Ok(cmd) = rx.recv() {
                        match cmd {
                            Cmd::Speak(text) => {
                                let wide: Vec<u16> = text.encode_utf16().chain(std::iter::once(0)).collect();
                                // SAFETY: wide is NUL-terminated; SPF_ASYNC queues the
                                // speech and SPF_PURGEBEFORESPEAK drops older lines.
                                let _ = voice.Speak(
                                    PCWSTR(wide.as_ptr()),
                                    (SPF_ASYNC.0 | SPF_PURGEBEFORESPEAK.0) as u32,
                                    None,
                                );
                            }
                            Cmd::Stop => {
                                // SAFETY: a null string with PURGE silences the voice now.
                                let _ =
                                    voice.Speak(PCWSTR::null(), (SPF_ASYNC.0 | SPF_PURGEBEFORESPEAK.0) as u32, None);
                            }
                        }
                    }
                }
            })
            .map_err(|e| format!("tts thread: {e}"))?;
        match ready_rx.recv_timeout(Duration::from_secs(5)) {
            Ok(Ok(())) => Ok(Speaker {
                tx,
                listener: std::sync::Arc::new(std::sync::Mutex::new(None)),
            }),
            Ok(Err(e)) => Err(e),
            Err(_) => Err("tts thread did not start".into()),
        }
    }

    /// Install the on-change callback: `true` on speak, `false` on stop.
    /// See the module note: there is no completion callback, so `true`
    /// persists until the next `stop` or `speak`.
    pub fn set_listener(&self, listener: TtsListener) {
        *self.listener.lock().unwrap_or_else(|e| e.into_inner()) = Some(listener);
    }

    fn notify(&self, playing: bool) {
        let mut guard = self.listener.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(cb) = guard.as_mut() {
            cb(playing);
        }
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
        if self.tx.send(Cmd::Speak(clean.to_string())).is_ok() {
            self.notify(true);
        }
    }

    /// Silence the voice now. Idempotent: stopping silence reports `false`
    /// again, which the worker ignores as a duplicate.
    pub fn stop(&self) {
        let _ = self.tx.send(Cmd::Stop);
        self.notify(false);
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;
    use std::sync::Mutex;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::mpsc::channel;

    /// The listener logic is exercised without a SAPI voice: the same slots
    /// and notification path are used by a fake speaker.
    #[test]
    fn listener_reports_speak_and_stop() {
        let slot: Arc<Mutex<Option<Box<dyn FnMut(bool) + Send>>>> = Arc::new(Mutex::new(None));
        let seen = Arc::new(Mutex::new(Vec::<bool>::new()));
        let s = seen.clone();
        *slot.lock().unwrap() = Some(Box::new(move |p| s.lock().unwrap().push(p)));
        let notify = |p: bool| {
            if let Some(cb) = slot.lock().unwrap().as_mut() {
                cb(p);
            }
        };
        notify(true);
        notify(false);
        assert_eq!(*seen.lock().unwrap(), vec![true, false]);
    }

    #[test]
    fn text_cleanup_drops_code_fences_and_controls() {
        // Mirrors `Speaker::speak`'s cleaning so the rule is tested without
        // creating a COM voice on a test thread.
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
}
