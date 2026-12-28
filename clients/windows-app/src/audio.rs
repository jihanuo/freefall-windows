//! Microphone capture and agent voice playback (cpal; WASAPI on Windows).
//!
//! The brain speaks PCM16 24 kHz mono both ways: microphone audio goes out as
//! `AudioIn` media frames in 20 ms chunks (480 samples), and `voice_out`
//! chunks from the brain are played as they arrive.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

/// Smoothing of the microphone level tap: the fraction of the previous
/// estimate that survives each 20 ms chunk (one-pole low-pass, ~60 ms).
const LEVEL_SMOOTHING: f32 = 0.7;
/// Per-chunk level gain: a normal speaking voice lands around 0.3–0.7.
const LEVEL_GAIN: f32 = 4.0;

use cpal::traits::{DeviceTrait, HostTrait, StreamTrait};
use cpal::{FromSample, Sample, SampleFormat, SizedSample, StreamConfig};

/// The sample rate the brain uses for voice both ways.
pub const BRAIN_RATE: u32 = 24_000;
/// 20 ms at 24 kHz.
const CHUNK_SAMPLES: usize = 480;

/// Linear resampler from `rate_in` to `rate_out`, mono. One instance per
/// audio stream; state carries across callbacks so the stream stays smooth.
struct Resampler {
    step: f64,
    /// Next output position in input samples, relative to `buf[0]`.
    pos: f64,
    buf: Vec<f32>,
}

impl Resampler {
    fn new(rate_in: u32, rate_out: u32) -> Self {
        Resampler {
            step: rate_in as f64 / rate_out.max(1) as f64,
            pos: 0.0,
            buf: Vec::new(),
        }
    }

    /// Forget the overlap sample and fractional position (used by `stop`,
    /// so audio from before a stop cannot leak into the next utterance).
    fn reset(&mut self) {
        self.buf.clear();
        self.pos = 0.0;
    }

    /// Feed input samples, push resampled output into `out`.
    fn push(&mut self, input: &[f32], out: &mut Vec<f32>) {
        self.buf.extend_from_slice(input);
        let last = self.buf.len().saturating_sub(1);
        while self.pos < last as f64 {
            let i = self.pos.floor() as usize;
            let frac = (self.pos - i as f64) as f32;
            let a = self.buf[i];
            let b = self.buf[i + 1];
            out.push(a + (b - a) * frac);
            self.pos += self.step;
        }
        // Keep one sample of overlap for interpolation across callbacks.
        let keep_from = (self.pos.floor() as usize).min(last);
        if keep_from > 0 {
            self.buf.drain(..keep_from);
            self.pos -= keep_from as f64;
        }
    }
}

fn mono_f32<T>(data: &[T], channels: usize) -> Vec<f32>
where
    T: Sample,
    f32: FromSample<T>,
{
    let channels = channels.max(1);
    data.chunks(channels)
        .map(|frame| {
            let sum: f32 = frame.iter().map(|&s| f32::from_sample(s)).sum();
            sum / frame.len() as f32
        })
        .collect()
}

fn clamp_i16(v: f32) -> i16 {
    (v.clamp(-1.0, 1.0) * i16::MAX as f32) as i16
}

/// Raw RMS of one 20 ms chunk (0..1 for full-scale input).
fn rms(samples: &[f32]) -> f32 {
    if samples.is_empty() {
        return 0.0;
    }
    let sum: f32 = samples.iter().map(|v| v * v).sum();
    (sum / samples.len() as f32).sqrt()
}

/// One-pole smoothing of a raw RMS into a 0..1 display level.
fn smooth_level(prev: f32, raw_rms: f32) -> f32 {
    let boosted = (raw_rms * LEVEL_GAIN).clamp(0.0, 1.0);
    (prev * LEVEL_SMOOTHING + boosted * (1.0 - LEVEL_SMOOTHING)).clamp(0.0, 1.0)
}

/// Turn a microphone's device-rate frames into 20 ms PCM16 24 kHz chunks,
/// reporting the smoothed level after each chunk.
fn input_handler<T>(
    rate: u32,
    channels: usize,
    recording: Arc<AtomicBool>,
    epoch: Arc<AtomicU64>,
    mut on_chunk: impl FnMut(u64, Vec<u8>) + Send + 'static,
    mut on_level: impl FnMut(f32) + Send + 'static,
) -> impl FnMut(&[T]) + Send + 'static
where
    T: SizedSample + Send + 'static,
    f32: FromSample<T>,
{
    let mut resampler = Resampler::new(rate, BRAIN_RATE);
    let mut current = 0;
    let mut pending: Vec<f32> = Vec::with_capacity(CHUNK_SAMPLES * 2);
    let mut mono = Vec::new();
    let mut out = Vec::new();
    let mut level = 0.0f32;
    let mut chunk: Vec<f32> = Vec::with_capacity(CHUNK_SAMPLES);
    move |data: &[T]| {
        if !recording.load(Ordering::Relaxed) || data.is_empty() {
            return;
        }
        let generation = epoch.load(Ordering::Acquire);
        if current != generation {
            current = generation;
            pending.clear();
            resampler.reset();
            level = 0.0;
        }
        mono.clear();
        out.clear();
        mono.extend(mono_f32(data, channels));
        resampler.push(&mono, &mut out);
        // The level is measured on the resampled mono samples, before the
        // i16 conversion clamps them, so a loud input still shows as loud.
        pending.extend_from_slice(&out);
        while pending.len() >= CHUNK_SAMPLES {
            chunk.clear();
            chunk.extend(pending.drain(..CHUNK_SAMPLES));
            let mut bytes = Vec::with_capacity(CHUNK_SAMPLES * 2);
            for &v in &chunk {
                bytes.extend_from_slice(&clamp_i16(v).to_le_bytes());
            }
            let raw = rms(&chunk);
            if !recording.load(Ordering::Acquire) || epoch.load(Ordering::Acquire) != generation {
                return;
            }
            if generation != 0 {
                on_chunk(generation, bytes);
            }
            level = smooth_level(level, raw);
            on_level(level);
        }
    }
}

fn build_input<T>(
    device: &cpal::Device,
    config: &StreamConfig,
    failed: Arc<AtomicBool>,
    handler: impl FnMut(&[T]) + Send + 'static,
) -> Result<cpal::Stream, String>
where
    T: SizedSample + Send + 'static,
    f32: FromSample<T>,
{
    let err_fn = move |_: cpal::Error| failed.store(true, Ordering::Release);
    let mut handler = handler;
    device
        .build_input_stream::<T, _, _>(
            *config,
            move |data: &[T], _: &cpal::InputCallbackInfo| handler(data),
            err_fn,
            None,
        )
        .map_err(|e| format!("microphone stream: {e}"))
}

/// The default microphone. The stream is built once and stays paused between
/// push-to-talk holds (`start` plays, `stop` pauses), so a hold starts at once.
pub struct Mic {
    failed: Arc<AtomicBool>,
    stream: cpal::Stream,
    recording: Arc<AtomicBool>,
    epoch: Arc<AtomicU64>,
}

impl Mic {
    pub fn new<F>(on_chunk: F) -> Result<Mic, String>
    where
        F: FnMut(Vec<u8>) + Send + 'static,
    {
        Mic::new_with_level(on_chunk, |_| {})
    }
    pub fn new_with_level<F, L>(mut on_chunk: F, on_level: L) -> Result<Mic, String>
    where
        F: FnMut(Vec<u8>) + Send + 'static,
        L: FnMut(f32) + Send + 'static,
    {
        Mic::open("default", move |_, b| on_chunk(b), on_level)
    }

    /// The UI receives an opaque process-local selection key, never the WASAPI path.
    pub fn devices() -> Vec<(String, String)> {
        let mut out = vec![("default".to_owned(), "System default".to_owned())];
        if let Ok(inputs) = cpal::default_host().input_devices() {
            for d in inputs {
                if let (Some(id), Ok(desc)) = (Self::key(&d), d.description()) {
                    out.push((id, desc.name().chars().filter(|c| !c.is_control()).take(96).collect()));
                }
            }
        }
        out
    }
    fn key(d: &cpal::Device) -> Option<String> {
        use std::hash::{BuildHasher, RandomState};
        static SALT: std::sync::OnceLock<RandomState> = std::sync::OnceLock::new();
        let raw = d.id().ok()?.to_string();
        Some(format!("mic-{:016x}", SALT.get_or_init(RandomState::new).hash_one(raw)))
    }
    pub fn open<F, L>(selection: &str, on_chunk: F, on_level: L) -> Result<Mic, String>
    where
        F: FnMut(u64, Vec<u8>) + Send + 'static,
        L: FnMut(f32) + Send + 'static,
    {
        let mut on_chunk = Some(on_chunk);
        let mut on_level = Some(on_level);
        // cpal builds exactly one stream per call, so the callbacks move into
        // it once; the other arms below are never reached with them missing.
        let take = |c: &mut Option<F>| c.take().expect("microphone callback taken once");
        let take_l = |l: &mut Option<L>| l.take().expect("microphone level callback taken once");
        let host = cpal::default_host();
        let device = if selection == "default" {
            host.default_input_device()
        } else {
            host.input_devices()
                .ok()
                .and_then(|mut devices| devices.find(|d| Self::key(d).as_deref() == Some(selection)))
        }
        .ok_or("microphone_unavailable")?;
        let supported = device.default_input_config().map_err(|e| format!("microphone: {e}"))?;
        let format = supported.sample_format();
        let config: StreamConfig = supported.config();
        let channels = config.channels as usize;
        let rate = config.sample_rate;
        let recording = Arc::new(AtomicBool::new(false));
        let failed = Arc::new(AtomicBool::new(false));
        let epoch = Arc::new(AtomicU64::new(0));

        let stream = match format {
            SampleFormat::I16 => build_input::<i16>(
                &device,
                &config,
                failed.clone(),
                input_handler::<i16>(
                    rate,
                    channels,
                    recording.clone(),
                    epoch.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            SampleFormat::F32 => build_input::<f32>(
                &device,
                &config,
                failed.clone(),
                input_handler::<f32>(
                    rate,
                    channels,
                    recording.clone(),
                    epoch.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            SampleFormat::U16 => build_input::<u16>(
                &device,
                &config,
                failed.clone(),
                input_handler::<u16>(
                    rate,
                    channels,
                    recording.clone(),
                    epoch.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            SampleFormat::I32 => build_input::<i32>(
                &device,
                &config,
                failed.clone(),
                input_handler::<i32>(
                    rate,
                    channels,
                    recording.clone(),
                    epoch.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            SampleFormat::U32 => build_input::<u32>(
                &device,
                &config,
                failed.clone(),
                input_handler::<u32>(
                    rate,
                    channels,
                    recording.clone(),
                    epoch.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            other => return Err(format!("microphone sample format {other:?} is not supported")),
        };
        Ok(Mic {
            stream,
            recording,
            epoch,
            failed,
        })
    }

    /// Begin capturing (PTT held / Live on).
    pub fn start(&self) {
        let _ = self.begin(u64::MAX);
    }
    pub fn failed(&self) -> bool {
        self.failed.load(Ordering::Acquire)
    }
    /// Generation 0 is local level test only. It cannot forward PCM.
    pub fn begin(&self, generation: u64) -> bool {
        self.epoch.store(generation, Ordering::Release);
        self.recording.store(true, Ordering::SeqCst);
        if self.failed() || self.stream.play().is_err() {
            self.recording.store(false, Ordering::Release);
            self.failed.store(true, Ordering::Release);
            return false;
        }
        true
    }

    /// Stop capturing; in-flight chunks are dropped by the callback.
    pub fn stop(&self) {
        self.recording.store(false, Ordering::SeqCst);
        let _ = self.stream.pause();
    }
}

/// Compatibility callback: `true` when speech starts playing, `false` when it
/// ends (completed or stopped). New code that needs to tell a natural end
/// from a user stop should use [`SpeechUpdate`] / [`Player::set_speech_listener`].
pub type Listen = Box<dyn FnMut(bool) + Send>;

/// Detailed playback transition. `Completed` is a natural drain (not an
/// interruption); `Stopped` is a `stop()` that cut queued/playing speech.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SpeechUpdate {
    Playing,
    Completed,
    Stopped,
}

/// Called with every detailed transition. Runs under the player's state lock
/// (or the audio callback for `Completed`), so it must only record/send the
/// state and never call back into the player.
pub type UpdateListener = Box<dyn FnMut(SpeechUpdate) + Send>;

/// Mutable playback state shared between the session worker and the audio
/// callback. One lock serializes queue, resampler, flags, generation and
/// listener notifications, so a `stop()` can never race a late chunk into
/// playing and completion is ordered against a new push.
struct Playback {
    queue: VecDeque<f32>,
    out_rate: u32,
    resampler: Resampler,
    /// "The queue has not drained yet." The audio callback clears it when
    /// the last queued sample is played and reports `Completed`.
    playing: bool,
    /// `stop()` was called while the queue was non-empty or playing.
    interrupted: bool,
    /// Bumped by every `stop()`; a chunk tagged with an old generation is
    /// dropped instead of playing.
    generation: u64,
    listener: Option<Listen>,
    update_listener: Option<UpdateListener>,
}

impl Playback {
    fn new(out_rate: u32) -> Playback {
        Playback {
            queue: VecDeque::new(),
            out_rate,
            resampler: Resampler::new(BRAIN_RATE, out_rate),
            playing: false,
            interrupted: false,
            generation: 0,
            listener: None,
            update_listener: None,
        }
    }

    fn emit(&mut self, update: SpeechUpdate) {
        if let Some(cb) = self.update_listener.as_mut() {
            cb(update);
        }
        if let Some(cb) = self.listener.as_mut() {
            cb(update == SpeechUpdate::Playing);
        }
    }

    /// Queue one PCM16 24 kHz mono little-endian chunk. `expected` tags the
    /// chunk with a generation from [`Playback::generation`]; a mismatch
    /// (something was stopped after the chunk was captured) drops it.
    fn push_pcm(&mut self, pcm: &[u8], expected: Option<u64>) {
        if let Some(generation) = expected
            && generation != self.generation
        {
            return;
        }
        if pcm.len() < 2 {
            return;
        }
        let mut input = Vec::with_capacity(pcm.len() / 2);
        for pair in pcm.chunks_exact(2) {
            let s = i16::from_le_bytes([pair[0], pair[1]]);
            input.push(s as f32 / i16::MAX as f32);
        }
        let mut out = Vec::new();
        self.resampler.push(&input, &mut out);
        // Never lag behind by more than 8 s of speech: drop the oldest.
        let max_len = self.out_rate as usize * 8;
        self.queue.extend(out);
        while self.queue.len() > max_len {
            self.queue.pop_front();
        }
        if !self.queue.is_empty() && !self.playing {
            self.playing = true;
            self.interrupted = false;
            self.emit(SpeechUpdate::Playing);
        }
    }

    /// Silence now: clear the queue and resampler, bump the generation so
    /// in-flight chunks from before the stop are rejected, and report
    /// `Stopped` only if speech was actually cut (idempotent when idle).
    fn stop(&mut self) {
        let had = !self.queue.is_empty();
        self.queue.clear();
        self.resampler.reset();
        let was = self.playing;
        self.playing = false;
        self.generation = self.generation.wrapping_add(1);
        self.interrupted = had || was;
        if had || was {
            self.emit(SpeechUpdate::Stopped);
        }
    }

    /// Called at the end of each audio buffer: if the last queued sample has
    /// just been played, report the natural `Completed` transition once.
    fn finish_if_drained(&mut self) {
        if self.playing && self.queue.is_empty() {
            self.playing = false;
            self.interrupted = false;
            self.emit(SpeechUpdate::Completed);
        }
    }
}

/// Agent voice output (TTS / Live): plays PCM16 24 kHz mono chunks.
pub struct Player {
    _stream: cpal::Stream,
    playback: Arc<Mutex<Playback>>,
}

impl Player {
    pub fn new() -> Result<Player, String> {
        let host = cpal::default_host();
        let device = host
            .default_output_device()
            .ok_or("no speaker found: connect one and restart Freefall")?;
        let supported = device.default_output_config().map_err(|e| format!("speaker: {e}"))?;
        let format = supported.sample_format();
        let config: StreamConfig = supported.config();
        let out_rate = config.sample_rate;
        let playback = Arc::new(Mutex::new(Playback::new(out_rate)));
        let stream = match format {
            SampleFormat::F32 => build_output::<f32>(&device, &config, playback.clone())?,
            SampleFormat::I16 => build_output::<i16>(&device, &config, playback.clone())?,
            SampleFormat::U16 => build_output::<u16>(&device, &config, playback.clone())?,
            SampleFormat::I32 => build_output::<i32>(&device, &config, playback.clone())?,
            SampleFormat::U32 => build_output::<u32>(&device, &config, playback.clone())?,
            other => return Err(format!("speaker sample format {other:?} is not supported")),
        };
        stream.play().map_err(|e| format!("speaker: {e}"))?;
        Ok(Player {
            _stream: stream,
            playback,
        })
    }

    /// Install the compatibility callback: `true` when speech starts,
    /// `false` when it completes or is stopped. Runs under the player's state
    /// lock; it must not call back into the player.
    pub fn set_listener(&self, listener: Listen) {
        self.playback.lock().unwrap_or_else(|e| e.into_inner()).listener = Some(listener);
    }

    /// Install the detailed transition callback (`Playing` / `Completed` /
    /// `Stopped`). Runs under the player's state lock; it must not call back
    /// into the player.
    pub fn set_speech_listener(&self, listener: UpdateListener) {
        self.playback.lock().unwrap_or_else(|e| e.into_inner()).update_listener = Some(listener);
    }

    /// Queue one `voice_out` chunk (PCM16 24 kHz mono, little-endian).
    pub fn push_pcm(&mut self, pcm: &[u8]) {
        self.playback
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .push_pcm(pcm, None);
    }

    /// Queue a chunk captured under `generation` (see [`Player::generation`]):
    /// chunks from before a `stop()` are dropped instead of playing.
    pub fn push_pcm_generation(&mut self, pcm: &[u8], generation: u64) {
        self.playback
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .push_pcm(pcm, Some(generation));
    }

    /// Current playback generation; bumped by every `stop()`.
    pub fn generation(&self) -> u64 {
        self.playback.lock().unwrap_or_else(|e| e.into_inner()).generation
    }

    /// Silence now (Esc, stop, a new push to talk). Idempotent: a second call
    /// with an already empty queue changes nothing and fires nothing.
    /// [`Player::last_stop_was_interrupt`] tells whether this call cut speech
    /// that was still queued or playing.
    pub fn stop(&self) {
        self.playback.lock().unwrap_or_else(|e| e.into_inner()).stop();
    }

    /// True while queued speech has not been played yet (cleared by the audio
    /// callback when the queue drains, which also reports `Completed`).
    pub fn is_playing(&self) -> bool {
        self.playback.lock().unwrap_or_else(|e| e.into_inner()).playing
    }

    /// True if the last `stop()` cut speech that was still queued or playing.
    pub fn last_stop_was_interrupt(&self) -> bool {
        self.playback.lock().unwrap_or_else(|e| e.into_inner()).interrupted
    }
}

/// Speaker stream: plays queued samples and reports natural completion when
/// the queue drains.
fn build_output<T>(
    device: &cpal::Device,
    config: &StreamConfig,
    playback: Arc<Mutex<Playback>>,
) -> Result<cpal::Stream, String>
where
    T: SizedSample + FromSample<f32>,
{
    let channels = config.channels.max(1) as usize;
    let err_fn = |e: cpal::Error| eprintln!("speaker stream error: {e}");
    device
        .build_output_stream::<T, _, _>(
            *config,
            move |data: &mut [T], _: &cpal::OutputCallbackInfo| {
                let mut p = playback.lock().unwrap_or_else(|e| e.into_inner());
                for frame in data.chunks_mut(channels) {
                    let v = p.queue.pop_front().unwrap_or(0.0);
                    let s: T = T::from_sample(v);
                    for out in frame.iter_mut() {
                        *out = s;
                    }
                }
                p.finish_if_drained();
            },
            err_fn,
            None,
        )
        .map_err(|e| format!("speaker stream: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pcm_chunk(samples: usize) -> Vec<u8> {
        let mut pcm = Vec::with_capacity(samples * 2);
        for i in 0..samples {
            let v = ((i as f32 * 0.1).sin() * 10_000.0) as i16;
            pcm.extend_from_slice(&v.to_le_bytes());
        }
        pcm
    }

    fn recorded_playback(rate: u32) -> (Playback, Arc<Mutex<Vec<SpeechUpdate>>>, Arc<Mutex<Vec<bool>>>) {
        let mut p = Playback::new(rate);
        let updates = Arc::new(Mutex::new(Vec::new()));
        let legacy = Arc::new(Mutex::new(Vec::new()));
        let u = updates.clone();
        p.update_listener = Some(Box::new(move |update| u.lock().unwrap().push(update)));
        let l = legacy.clone();
        p.listener = Some(Box::new(move |playing| l.lock().unwrap().push(playing)));
        (p, updates, legacy)
    }

    fn play(p: &mut Playback, samples: usize) {
        for _ in 0..samples {
            let _ = p.queue.pop_front();
        }
        p.finish_if_drained();
    }

    #[test]
    fn playback_reports_playing_then_natural_completion() {
        let (mut p, updates, legacy) = recorded_playback(48_000);
        p.push_pcm(&pcm_chunk(480), None);
        assert!(p.playing && !p.interrupted);
        assert_eq!(*updates.lock().unwrap(), vec![SpeechUpdate::Playing]);
        assert_eq!(*legacy.lock().unwrap(), vec![true]);
        // Halfway: still playing, no premature completion.
        let half = p.queue.len() / 2;
        play(&mut p, half);
        assert!(p.playing);
        assert_eq!(*updates.lock().unwrap(), vec![SpeechUpdate::Playing]);
        // The audio callback drains the rest.
        let rest = p.queue.len();
        play(&mut p, rest);
        assert!(!p.playing && !p.interrupted);
        assert_eq!(
            *updates.lock().unwrap(),
            vec![SpeechUpdate::Playing, SpeechUpdate::Completed]
        );
        assert_eq!(*legacy.lock().unwrap(), vec![true, false]);
        // Repeating the callback on silence reports nothing new.
        play(&mut p, 100);
        assert_eq!(updates.lock().unwrap().len(), 2);
    }

    #[test]
    fn stop_clears_queue_resampler_and_reports_stopped() {
        let (mut p, updates, legacy) = recorded_playback(48_000);
        p.push_pcm(&pcm_chunk(480), None);
        play(&mut p, 10);
        let old_generation = p.generation;
        p.stop();
        assert!(p.queue.is_empty(), "queue cleared");
        assert!(p.resampler.buf.is_empty() && p.resampler.pos == 0.0, "resampler reset");
        assert!(!p.playing && p.interrupted);
        assert_eq!(p.generation, old_generation.wrapping_add(1));
        assert_eq!(
            *updates.lock().unwrap(),
            vec![SpeechUpdate::Playing, SpeechUpdate::Stopped]
        );
        assert_eq!(*legacy.lock().unwrap(), vec![true, false]);
        // Draining after stop yields no samples and no completion event.
        play(&mut p, 10_000);
        assert_eq!(updates.lock().unwrap().len(), 2);
        // A chunk captured before the stop is dropped, not played.
        p.push_pcm(&pcm_chunk(480), Some(old_generation));
        assert!(p.queue.is_empty() && !p.playing);
        assert_eq!(updates.lock().unwrap().len(), 2);
        // Speech from the new generation plays and resets the interrupt flag.
        p.push_pcm(&pcm_chunk(480), Some(p.generation));
        assert!(p.playing && !p.interrupted);
        assert_eq!(
            *updates.lock().unwrap(),
            vec![SpeechUpdate::Playing, SpeechUpdate::Stopped, SpeechUpdate::Playing]
        );
    }

    #[test]
    fn stop_when_idle_is_silent_and_repeated_stop_is_idempotent() {
        let (mut p, updates, legacy) = recorded_playback(48_000);
        p.stop();
        p.stop();
        assert!(updates.lock().unwrap().is_empty());
        assert!(legacy.lock().unwrap().is_empty());
        assert!(!p.interrupted && !p.playing);
        p.push_pcm(&pcm_chunk(480), None);
        p.stop();
        p.stop();
        assert_eq!(
            *updates.lock().unwrap(),
            vec![SpeechUpdate::Playing, SpeechUpdate::Stopped]
        );
    }

    #[test]
    fn a_new_utterance_after_completion_reports_playing_again() {
        let (mut p, updates, _legacy) = recorded_playback(48_000);
        p.push_pcm(&pcm_chunk(480), None);
        let n = p.queue.len();
        play(&mut p, n);
        p.push_pcm(&pcm_chunk(480), None);
        assert!(p.playing);
        let n = p.queue.len();
        play(&mut p, n);
        assert_eq!(
            *updates.lock().unwrap(),
            vec![
                SpeechUpdate::Playing,
                SpeechUpdate::Completed,
                SpeechUpdate::Playing,
                SpeechUpdate::Completed,
            ]
        );
    }

    #[test]
    fn resampler_doubles_and_halves_without_jumps() {
        let mut up = Resampler::new(24_000, 48_000);
        let mut out = Vec::new();
        up.push(&[0.0, 1.0, 2.0, 3.0], &mut out);
        up.push(&[4.0, 5.0, 6.0, 7.0], &mut out);
        // About two output samples per input sample.
        assert!((out.len() as i64 - 15).abs() <= 2, "len {}", out.len());
        assert!(out.windows(2).all(|w| w[1] >= w[0]), "monotonic: {out:?}");
        let mut down = Resampler::new(48_000, 24_000);
        let mut out = Vec::new();
        down.push(&[0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0], &mut out);
        assert!((out.len() as i64 - 3).abs() <= 1, "len {}", out.len());
    }

    #[test]
    fn resampler_output_is_continuous_across_chunk_boundaries() {
        let input: Vec<f32> = (0..1000).map(|i| (i as f32 * 0.07).sin()).collect();
        for (rate_in, rate_out) in [(24_000u32, 48_000u32), (48_000, 24_000), (44_100, 48_000)] {
            let mut one = Resampler::new(rate_in, rate_out);
            let mut expected = Vec::new();
            one.push(&input, &mut expected);
            for split in [1, 7, 499, 999] {
                let mut chunked = Resampler::new(rate_in, rate_out);
                let mut actual = Vec::new();
                chunked.push(&input[..split], &mut actual);
                chunked.push(&input[split..], &mut actual);
                assert_eq!(
                    actual.len(),
                    expected.len(),
                    "rates {rate_in}->{rate_out} split {split}"
                );
                assert!(
                    actual.iter().zip(&expected).all(|(a, b)| (a - b).abs() < 1e-4),
                    "rates {rate_in}->{rate_out} split {split} differs"
                );
            }
        }
    }

    #[test]
    fn resampler_keeps_a_sine_frequency_and_reset_drops_stale_samples() {
        let input: Vec<f32> = (0..4800)
            .map(|i| (2.0 * std::f32::consts::PI * 1000.0 * i as f32 / 48_000.0).sin())
            .collect();
        let mut down = Resampler::new(48_000, 16_000);
        let mut out = Vec::new();
        down.push(&input, &mut out);
        assert!((out.len() as i64 - 1600).abs() <= 2, "len {}", out.len());
        let crossings = out.windows(2).filter(|w| w[0] <= 0.0 && w[1] > 0.0).count();
        assert!(
            (crossings as i64 - 100).abs() <= 2,
            "1 kHz in 0.1 s: {crossings} crossings"
        );

        // Reset makes the next push behave like a fresh resampler.
        down.reset();
        let mut after_reset = Vec::new();
        down.push(&[0.5, 0.5, 0.5], &mut after_reset);
        let mut fresh = Resampler::new(48_000, 16_000);
        let mut fresh_out = Vec::new();
        fresh.push(&[0.5, 0.5, 0.5], &mut fresh_out);
        assert_eq!(after_reset, fresh_out);
    }

    #[test]
    fn rms_matches_a_sine_and_is_empty_safe() {
        assert_eq!(rms(&[]), 0.0);
        assert_eq!(rms(&[0.0; 480]), 0.0);
        let full = rms(&[1.0; 480]);
        assert!((full - 1.0).abs() < 1e-5, "{full}");
        // A full-scale square wave at half duty: RMS = 1/sqrt(2).
        let mut alt = [0.0f32; 480];
        for (i, v) in alt.iter_mut().enumerate() {
            *v = if i % 2 == 0 { 0.0 } else { 1.0 };
        }
        assert!((rms(&alt) - std::f32::consts::FRAC_1_SQRT_2).abs() < 1e-3);
    }

    #[test]
    fn level_smooths_and_stays_in_range() {
        // Silence stays silent; a full-scale chunk rises but the one-pole
        // smoother keeps the first step short (it must not snap to the top).
        assert_eq!(smooth_level(0.0, 0.0), 0.0);
        let step = smooth_level(0.0, 5.0);
        assert!(step > 0.0 && step < 1.0, "{step}");
        // Repeated full-scale input saturates within a second of chunks.
        let mut loud = 0.0;
        for _ in 0..40 {
            loud = smooth_level(loud, 5.0);
            assert!((0.0..=1.0).contains(&loud), "{loud}");
        }
        assert!(loud > 0.99, "saturates: {loud}");
        // A quiet chunk rises only partway; a loud one reaches full through
        // the 4x display gain (RMS 0.25 is normal speech, 0.5 is loud).
        let quiet = smooth_level(0.0, 0.05);
        assert!(quiet > 0.0 && quiet < 1.0, "{quiet}");
        let first = smooth_level(0.0, 0.5);
        assert!(first > quiet && first <= 1.0, "{first}");
        // Decay is monotonic towards zero and never negative.
        let mut lvl = 1.0;
        for _ in 0..50 {
            let next = smooth_level(lvl, 0.0);
            assert!(next <= lvl && next >= 0.0, "{next}");
            lvl = next;
        }
        assert!(lvl < 0.01, "decayed to {lvl}");
    }

    #[test]
    fn audio_tail_never_crosses_a_turn_or_local_test() {
        let epoch = Arc::new(AtomicU64::new(0));
        let chunks = Arc::new(Mutex::new(vec![]));
        let c = chunks.clone();
        let mut handler = input_handler::<f32>(
            24_000,
            1,
            Arc::new(AtomicBool::new(true)),
            epoch.clone(),
            move |id, b| c.lock().unwrap().push((id, b)),
            |_| {},
        );
        handler(&vec![0.8; 1024]);
        assert!(chunks.lock().unwrap().is_empty());
        epoch.store(1, Ordering::Release);
        handler(&vec![0.5; 470]);
        epoch.store(2, Ordering::Release);
        handler(&vec![0.0; 500]);
        assert_eq!(chunks.lock().unwrap().as_slice(), &[(2, vec![0; 960])]);
    }

    #[test]
    fn input_handler_emits_one_level_per_chunk() {
        // 24 kHz f32 mono in: 1440 input samples = two full 20 ms chunks
        // (the resampler keeps one sample of overlap for interpolation).
        let recording = Arc::new(AtomicBool::new(true));
        let chunks = Arc::new(Mutex::new(Vec::<Vec<u8>>::new()));
        let levels = Arc::new(Mutex::new(Vec::<f32>::new()));
        let c = chunks.clone();
        let l = levels.clone();
        let mut handler = input_handler::<f32>(
            24_000,
            1,
            recording.clone(),
            Arc::new(AtomicU64::new(1)),
            move |_, b| c.lock().unwrap().push(b),
            move |v| l.lock().unwrap().push(v),
        );
        let data = vec![0.25f32; 1440];
        handler(&data);
        let chunks = chunks.lock().unwrap();
        let levels = levels.lock().unwrap();
        assert_eq!(chunks.len(), 2, "two 20 ms chunks");
        assert!(chunks.iter().all(|b| b.len() == CHUNK_SAMPLES * 2));
        assert_eq!(levels.len(), 2, "one level per chunk");
        assert!(levels[0] > 0.0, "{:?}", *levels);
        // Smoothed: the second chunk is above the first (rising), not equal.
        assert!(levels[1] > levels[0], "{:?}", *levels);
        // Paused: nothing is emitted.
        recording.store(false, Ordering::SeqCst);
        handler(&data);
        assert_eq!(chunks.len(), 2);
        assert_eq!(levels.len(), 2);
    }
}
