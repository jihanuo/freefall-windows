//! Microphone capture and agent voice playback (cpal; WASAPI on Windows).
//!
//! The brain speaks PCM16 24 kHz mono both ways: microphone audio goes out as
//! `AudioIn` media frames in 20 ms chunks (480 samples), and `voice_out`
//! chunks from the brain are played as they arrive.

use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, Ordering};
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
    mut on_chunk: impl FnMut(Vec<u8>) + Send + 'static,
    mut on_level: impl FnMut(f32) + Send + 'static,
) -> impl FnMut(&[T]) + Send + 'static
where
    T: SizedSample + Send + 'static,
    f32: FromSample<T>,
{
    let mut resampler = Resampler::new(rate, BRAIN_RATE);
    let mut pending: Vec<f32> = Vec::with_capacity(CHUNK_SAMPLES * 2);
    let mut mono = Vec::new();
    let mut out = Vec::new();
    let mut level = 0.0f32;
    let mut chunk: Vec<f32> = Vec::with_capacity(CHUNK_SAMPLES);
    move |data: &[T]| {
        if !recording.load(Ordering::Relaxed) || data.is_empty() {
            return;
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
            on_chunk(bytes);
            level = smooth_level(level, raw);
            on_level(level);
        }
    }
}

fn build_input<T>(
    device: &cpal::Device,
    config: &StreamConfig,
    handler: impl FnMut(&[T]) + Send + 'static,
) -> Result<cpal::Stream, String>
where
    T: SizedSample + Send + 'static,
    f32: FromSample<T>,
{
    let err_fn = |e: cpal::Error| eprintln!("microphone stream error: {e}");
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
    stream: cpal::Stream,
    recording: Arc<AtomicBool>,
}

impl Mic {
    /// Build the default microphone stream, paused. `on_chunk` gets 20 ms
    /// PCM16 24 kHz mono chunks, little-endian.
    pub fn new<F>(on_chunk: F) -> Result<Mic, String>
    where
        F: FnMut(Vec<u8>) + Send + 'static,
    {
        Mic::new_with_level(on_chunk, |_| {})
    }

    /// As [`Mic::new`], plus `on_level`: a smoothed RMS level (0..1) called
    /// once per 20 ms chunk, from the audio callback thread. The callback must
    /// not block; it is called after `on_chunk` for the same chunk.
    pub fn new_with_level<F, L>(on_chunk: F, on_level: L) -> Result<Mic, String>
    where
        F: FnMut(Vec<u8>) + Send + 'static,
        L: FnMut(f32) + Send + 'static,
    {
        let mut on_chunk = Some(on_chunk);
        let mut on_level = Some(on_level);
        // cpal builds exactly one stream per call, so the callbacks move into
        // it once; the other arms below are never reached with them missing.
        let take = |c: &mut Option<F>| c.take().expect("microphone callback taken once");
        let take_l = |l: &mut Option<L>| l.take().expect("microphone level callback taken once");
        let host = cpal::default_host();
        let device = host
            .default_input_device()
            .ok_or("no microphone found: connect one and restart Freefall")?;
        let supported = device.default_input_config().map_err(|e| format!("microphone: {e}"))?;
        let format = supported.sample_format();
        let config: StreamConfig = supported.config();
        let channels = config.channels as usize;
        let rate = config.sample_rate;
        let recording = Arc::new(AtomicBool::new(false));

        let stream = match format {
            SampleFormat::I16 => build_input::<i16>(
                &device,
                &config,
                input_handler::<i16>(
                    rate,
                    channels,
                    recording.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            SampleFormat::F32 => build_input::<f32>(
                &device,
                &config,
                input_handler::<f32>(
                    rate,
                    channels,
                    recording.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            SampleFormat::U16 => build_input::<u16>(
                &device,
                &config,
                input_handler::<u16>(
                    rate,
                    channels,
                    recording.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            SampleFormat::I32 => build_input::<i32>(
                &device,
                &config,
                input_handler::<i32>(
                    rate,
                    channels,
                    recording.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            SampleFormat::U32 => build_input::<u32>(
                &device,
                &config,
                input_handler::<u32>(
                    rate,
                    channels,
                    recording.clone(),
                    take(&mut on_chunk),
                    take_l(&mut on_level),
                ),
            )?,
            other => return Err(format!("microphone sample format {other:?} is not supported")),
        };
        Ok(Mic { stream, recording })
    }

    /// Begin capturing (PTT held / Live on).
    pub fn start(&self) {
        self.recording.store(true, Ordering::SeqCst);
        let _ = self.stream.play();
    }

    /// Stop capturing; in-flight chunks are dropped by the callback.
    pub fn stop(&self) {
        self.recording.store(false, Ordering::SeqCst);
        let _ = self.stream.pause();
    }
}

/// Called with `true` when speech is queued and `false` when it is silenced.
pub type Listen = Box<dyn FnMut(bool) + Send>;

/// Agent voice output (TTS / Live): plays PCM16 24 kHz mono chunks.
pub struct Player {
    _stream: cpal::Stream,
    queue: Arc<Mutex<VecDeque<f32>>>,
    out_rate: u32,
    resampler: Resampler,
    /// `playing` = "the queue has not drained yet". The audio callback clears
    /// it when the last queued sample is played, so the listener sees the
    /// transition without polling.
    playing: Arc<AtomicBool>,
    /// `stop()` was called while the queue was non-empty.
    interrupted: AtomicBool,
    /// Fired on every `playing` transition. Behind its own lock (never taken
    /// while the queue lock is held) so `stop(&self)` can fire it; always
    /// called outside the queue lock and on the worker thread that pushed or
    /// stopped, so a listener may send to the UI channel but must not call
    /// back into this player.
    listener: ListenerSlot,
}

/// `None` until [`Player::set_listener`]; shared so `&self` methods fire it.
type ListenerSlot = Arc<Mutex<Option<Listen>>>;

fn fire_listener(slot: &ListenerSlot, playing: bool) {
    let mut guard = slot.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(cb) = guard.as_mut() {
        cb(playing);
    }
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
        let channels = config.channels;
        let out_rate = config.sample_rate;
        let queue: Arc<Mutex<VecDeque<f32>>> = Arc::new(Mutex::new(VecDeque::new()));
        let playing = Arc::new(AtomicBool::new(false));
        let stream = match format {
            SampleFormat::F32 => build_output::<f32>(&device, &config, queue.clone(), playing.clone())?,
            SampleFormat::I16 => build_output::<i16>(&device, &config, queue.clone(), playing.clone())?,
            SampleFormat::U16 => build_output::<u16>(&device, &config, queue.clone(), playing.clone())?,
            SampleFormat::I32 => build_output::<i32>(&device, &config, queue.clone(), playing.clone())?,
            SampleFormat::U32 => build_output::<u32>(&device, &config, queue.clone(), playing.clone())?,
            other => return Err(format!("speaker sample format {other:?} is not supported")),
        };
        stream.play().map_err(|e| format!("speaker: {e}"))?;
        let _ = channels;
        Ok(Player {
            _stream: stream,
            queue,
            out_rate,
            resampler: Resampler::new(BRAIN_RATE, out_rate),
            playing,
            interrupted: AtomicBool::new(false),
            listener: Arc::new(Mutex::new(None)),
        })
    }

    /// Install the on-change callback: `true` when speech is queued, `false`
    /// when `stop` silences it. Called after the queue lock is released.
    pub fn set_listener(&self, listener: Listen) {
        *self.listener.lock().unwrap_or_else(|e| e.into_inner()) = Some(listener);
    }

    /// Queue one `voice_out` chunk (PCM16 24 kHz mono, little-endian).
    pub fn push_pcm(&mut self, pcm: &[u8]) {
        let mut input = Vec::with_capacity(pcm.len() / 2);
        for pair in pcm.chunks_exact(2) {
            let s = i16::from_le_bytes([pair[0], pair[1]]);
            input.push(s as f32 / i16::MAX as f32);
        }
        let mut out = Vec::new();
        self.resampler.push(&input, &mut out);
        let queued = match self.queue.lock() {
            Ok(mut q) => {
                // Never lag behind by more than 8 s of speech: drop the oldest.
                let max_len = self.out_rate as usize * 8;
                q.extend(out);
                while q.len() > max_len {
                    q.pop_front();
                }
                !q.is_empty()
            }
            Err(_) => false,
        };
        // The lock is released here; the listener runs outside it.
        if queued && !self.playing.swap(true, Ordering::Relaxed) {
            fire_listener(&self.listener, true);
        }
    }

    /// Silence now (Esc, stop, a new push to talk). Idempotent: a second call
    /// with an already empty queue changes nothing and fires nothing.
    /// [`Player::last_stop_was_interrupt`] tells whether this call cut speech
    /// that was still queued or playing.
    pub fn stop(&self) {
        let had = match self.queue.lock() {
            Ok(mut q) => {
                let had = !q.is_empty();
                q.clear();
                had
            }
            Err(mut e) => {
                let had = !e.get_mut().is_empty();
                e.get_mut().clear();
                had
            }
        };
        let was = self.playing.swap(false, Ordering::Relaxed);
        self.interrupted.store(had || was, Ordering::Relaxed);
        if was {
            fire_listener(&self.listener, false);
        }
    }

    /// True while queued speech has not been played yet (an estimate based
    /// on the queue: the audio callback clears it when the queue drains).
    pub fn is_playing(&self) -> bool {
        self.playing.load(Ordering::Relaxed)
    }

    /// True if the last `stop()` cut speech that was still queued or playing.
    pub fn last_stop_was_interrupt(&self) -> bool {
        self.interrupted.load(Ordering::Relaxed)
    }
}

/// Speaker stream; `playing` is cleared as soon as the queue is drained so
/// the player's estimate ends with the audio.
fn build_output<T>(
    device: &cpal::Device,
    config: &StreamConfig,
    queue: Arc<Mutex<VecDeque<f32>>>,
    playing: Arc<AtomicBool>,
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
                let mut q = queue.lock().unwrap_or_else(|e| e.into_inner());
                for frame in data.chunks_mut(channels) {
                    let v = q.pop_front().unwrap_or(0.0);
                    let s: T = T::from_sample(v);
                    for out in frame.iter_mut() {
                        *out = s;
                    }
                }
                if q.is_empty() {
                    playing.store(false, Ordering::Relaxed);
                }
            },
            err_fn,
            None,
        )
        .map_err(|e| format!("speaker stream: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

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
            move |b| c.lock().unwrap().push(b),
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
