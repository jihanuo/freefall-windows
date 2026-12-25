"""V3 WP1 — continuous voice / audio pipeline.

This module builds the real-time speech layer on top of the existing audio
primitives (``EnergyVAD``, ``sources`` and the ``STT`` protocol) instead of
adding a second audio stack:

    audio source -> bounded ingress -> VAD -> utterance segmenter
                 -> ASR worker -> SpeechEvent stream (partial/stable/final)

Design constraints from the V3 guide:

- continuous listening is opt-in; closing the session or muting the microphone
  stops capture/processing, and events from an old generation are dropped;
- the capture callback only enqueues bounded chunks; ASR runs off that path;
- output events are versioned, sequenced per utterance and deduplicated;
  temporary partials may be overwritten, final and stop/ended events are never
  silently dropped when the event queue is full;
- playback has a cancel generation and a half-duplex echo guard (unless a real
  AEC is attached): assistant speech does not trigger a command back into the
  pipeline;
- the pipeline only emits transcripts and incremental-policy decisions. It
  never submits tasks or writes to the desktop.

No pause, stop or permission is claimed by a ``final`` transcript: task
execution still goes through the existing trusted TaskControl / Gateway gates.
"""

from __future__ import annotations

import array
import asyncio
import inspect
import os
import pathlib
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Literal

from .sources import resample
from .utterance import clean_transcript
from .vad import EnergyVAD

SPEECH_EVENT_SCHEMA_VERSION = 1
SPEECH_KINDS = ("speech_started", "partial", "stable", "final", "speech_ended", "error")
STREAM_RATE = 16000


@dataclass(frozen=True)
class SpeechEvent:
    """One versioned speech event (V3 interface contract section 4.2)."""

    session_id: str
    utterance_id: str
    seq: int
    kind: str
    text: str = ""
    start_ms: int = 0
    end_ms: int = 0
    generation: int = 0
    schema_version: int = SPEECH_EVENT_SCHEMA_VERSION
    event_id: str = ""
    monotonic_ms: float = 0.0
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in SPEECH_KINDS:
            raise ValueError(f"unknown speech event kind: {self.kind!r}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id or f"speech_{self.utterance_id}_{self.seq}",
            "session_id": self.session_id,
            "utterance_id": self.utterance_id,
            "seq": self.seq,
            "kind": self.kind,
            "text": self.text,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "generation": self.generation,
            "monotonic_ms": round(self.monotonic_ms, 3),
            "payload": dict(self.payload),
        }


class SpeechEventBus:
    """Bounded event buffer that coalesces subtitle partials.

    When full, older ``partial``/``stable`` entries are merged/replaced. A
    ``final``, ``speech_ended``, ``speech_started`` or ``error`` event is never
    dropped for a subtitle partial; the queue can grow a little beyond
    ``maxlen`` only in that case.
    """

    def __init__(self, maxlen: int = 64):
        self.maxlen = max(8, int(maxlen))
        self._items: deque[SpeechEvent] = deque()
        self.dropped_partials = 0

    def push(self, event: SpeechEvent) -> None:
        if event.kind in ("partial", "stable"):
            # Merge a newer subtitle snapshot for the same utterance/kind.
            for i in range(len(self._items) - 1, -1, -1):
                old = self._items[i]
                if old.utterance_id == event.utterance_id and old.kind == event.kind and old.generation == event.generation:
                    del self._items[i]
                    self.dropped_partials += 1
                    break
            if len(self._items) >= self.maxlen:
                for i, old in enumerate(self._items):
                    if old.kind in ("partial", "stable"):
                        del self._items[i]
                        self.dropped_partials += 1
                        break
        self._items.append(event)

    def drain(self) -> list[SpeechEvent]:
        out = list(self._items)
        self._items.clear()
        return out

    def __len__(self) -> int:
        return len(self._items)


# ------------------------------------------------------------------ ASR adapter


@dataclass
class ReplayAsr:
    """Deterministic ASR double for replay tests (never used in production)."""

    script: Any = None
    calls: int = 0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.calls += 1
        duration = (len(pcm) // 2) / float(rate or STREAM_RATE)
        if callable(self.script):
            maybe = self.script(duration, self.calls)
            text = await maybe if inspect.isawaitable(maybe) else maybe
        elif isinstance(self.script, (list, tuple)):
            if not self.script:
                return ""
            idx = min(self.calls - 1, len(self.script) - 1)
            text = self.script[idx]
        else:
            text = str(self.script or "")
        return clean_transcript(str(text or ""))


class SttAdapter:
    """Adapt the existing synchronous/async ``STT`` protocol to the pipeline."""

    def __init__(self, stt: Any):
        self.stt = stt

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        result = self.stt.transcribe(pcm, rate)
        if inspect.isawaitable(result):
            result = await result
        return clean_transcript(str(result or ""))


SHERPA_DEFAULT_REL = pathlib.Path("models") / "csukuangfj" / "sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"


def discover_sherpa_model(model_dir: str | os.PathLike | None = None, *, extra_roots: Iterable[str | os.PathLike] = ()) -> dict[str, str] | None:
    """Locate the Apache-2.0 streaming zh-en Zipformer model files.

    Search order: explicit directory, ``AIVELA_SHERPA_MODEL_DIR`` /
    ``FREEFALL_SHERPA_MODEL_DIR``, extra roots, packaged ``resources/asr`` or
    ``brain/models`` beside the interpreter, then the developer download under
    ``D:\\tools\\sherpa-onnx``. Returns None unless all four files exist.
    """
    import os
    import pathlib

    candidates = []
    if model_dir:
        candidates.append(pathlib.Path(model_dir))
    for env in ("AIVELA_SHERPA_MODEL_DIR", "FREEFALL_SHERPA_MODEL_DIR"):
        val = os.environ.get(env, "").strip()
        if val:
            candidates.append(pathlib.Path(val))
    candidates.extend(pathlib.Path(r) for r in extra_roots)
    try:
        here = pathlib.Path(sys.executable).resolve().parent if "sys" in globals() else pathlib.Path.cwd()
    except Exception:  # noqa: BLE001
        here = pathlib.Path.cwd()
    candidates.extend([
        here / "resources" / "asr" / "sherpa-streaming-zipformer-bilingual-zh-en",
        here / "models" / "sherpa-streaming-zipformer-bilingual-zh-en",
        here / "models" / SHERPA_DEFAULT_REL.name,
        pathlib.Path(r"D:\tools\sherpa-onnx") / SHERPA_DEFAULT_REL,
    ])
    names = (
        "encoder-epoch-99-avg-1.int8.onnx",
        "decoder-epoch-99-avg-1.int8.onnx",
        "joiner-epoch-99-avg-1.int8.onnx",
        "tokens.txt",
    )
    for cand in candidates:
        if not cand:
            continue
        if all((cand / n).is_file() for n in names):
            return {
                "dir": str(cand),
                "encoder": str(cand / names[0]),
                "decoder": str(cand / names[1]),
                "joiner": str(cand / names[2]),
                "tokens": str(cand / names[3]),
            }
    return None


_SHERPA_RECOGNIZERS: dict[tuple, Any] = {}
_SHERPA_RECOGNIZERS_LOCK = threading.Lock()


def _recognizer_for(files: dict[str, str], *, num_threads: int, provider: str,
                    sample_rate: int, greedy: bool):
    """Load one OnlineRecognizer per model/config and share it across streams.

    Recognizer construction (reading the ONNX weights) is the slow part (~1 s);
    each utterance/consumer still gets its own ``OnlineStream``. Sharing the
    recognizer lets a background warm-up make the first push-to-talk quick.
    """
    key = (files["dir"], int(num_threads), str(provider), int(sample_rate), bool(greedy))
    with _SHERPA_RECOGNIZERS_LOCK:
        recognizer = _SHERPA_RECOGNIZERS.get(key)
        if recognizer is None:
            import sherpa_onnx

            recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=files["tokens"],
                encoder=files["encoder"],
                decoder=files["decoder"],
                joiner=files["joiner"],
                num_threads=max(1, int(num_threads)),
                sample_rate=int(sample_rate),
                feature_dim=80,
                decoding_method="greedy_search" if greedy else "modified_beam_search",
                provider=str(provider),
            )
            _SHERPA_RECOGNIZERS[key] = recognizer
        return recognizer


class SherpaOnnxStreamingASR:
    """Local CPU streaming ASR via sherpa-onnx OnlineRecognizer (2.0.4).

    The adapter keeps one online stream per utterance and decodes only newly
    appended PCM. Two incremental APIs exist:

    - ``accept(cumulative_pcm)`` for ``StreamingVoicePipeline`` (prefix grows);
    - ``feed(chunk)`` + ``finish()`` for push to talk, where each 20 ms chunk
      is resampled on its own instead of re-resampling the whole recording.

    Model/runtime license: Apache-2.0; provenance and SHA-256 of the downloaded
    model are recorded outside the repo (``D:\\tools\\sherpa-onnx\\PROVENANCE.json``).
    No raw audio is persisted by this adapter.
    """

    def __init__(self, model_dir: str | os.PathLike | None = None, *,
                 num_threads: int = 2, provider: str = "cpu",
                 sample_rate: int = STREAM_RATE, greedy: bool = True):
        try:
            import sherpa_onnx  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("sherpa-onnx is not installed in this interpreter") from exc
        files = discover_sherpa_model(model_dir)
        if files is None:
            raise RuntimeError("sherpa-onnx bilingual streaming model was not found")
        self.model = files
        self.sample_rate = int(sample_rate)
        self._recognizer = _recognizer_for(
            files,
            num_threads=num_threads,
            provider=provider,
            sample_rate=self.sample_rate,
            greedy=greedy,
        )
        self._stream = None
        self._last_pcm = b""
        self.decode_calls = 0
        self.reset_calls = 0

    def reset(self) -> None:
        self._stream = None
        self._last_pcm = b""
        self.reset_calls += 1

    def _ensure_stream(self):
        if self._stream is None:
            self._stream = self._recognizer.create_stream()
        return self._stream

    def accept(self, pcm: bytes, rate: int = STREAM_RATE) -> str:
        """Accept appended PCM16 mono, decode ready frames and return current text."""
        if not pcm:
            return ""
        rate = int(rate or self.sample_rate)
        if rate != self.sample_rate:
            pcm = resample(pcm, rate, self.sample_rate)
        if not self._last_pcm or not pcm.startswith(self._last_pcm):
            if self._last_pcm:
                self.reset()
            else:
                self._stream = None
            stream = self._ensure_stream()
            tail = pcm
        else:
            stream = self._ensure_stream()
            tail = pcm[len(self._last_pcm):]
        if tail:
            arr = array.array("h")
            arr.frombytes(tail[: len(tail) // 2 * 2])
            if arr:
                stream.accept_waveform(self.sample_rate, [v / 32768.0 for v in arr])
            self._last_pcm = pcm
        while self._recognizer.is_ready(stream):
            self._recognizer.decode_stream(stream)
            self.decode_calls += 1
        return clean_transcript(str(self._recognizer.get_result(stream) or ""))

    def feed(self, chunk: bytes, rate: int = STREAM_RATE) -> str:
        """Incremental utterance API: accept only the next PCM16 chunk.

        Call after ``reset()`` (or on a fresh adapter); do not mix with
        ``accept()`` on the same utterance. Chunks from the app are 20 ms
        (480 samples at 24 kHz), which resample exactly one chunk at a time.
        """
        if not chunk:
            return self.result()
        rate = int(rate or self.sample_rate)
        if rate != self.sample_rate:
            chunk = resample(chunk, rate, self.sample_rate)
        stream = self._ensure_stream()
        arr = array.array("h")
        arr.frombytes(chunk[: len(chunk) // 2 * 2])
        if arr:
            stream.accept_waveform(self.sample_rate, [v / 32768.0 for v in arr])
        while self._recognizer.is_ready(stream):
            self._recognizer.decode_stream(stream)
            self.decode_calls += 1
        return self.result()

    def result(self) -> str:
        stream = self._stream
        if stream is None:
            return ""
        return clean_transcript(str(self._recognizer.get_result(stream) or ""))

    def finish(self) -> str:
        """Flush remaining frames of the incremental utterance and return text."""
        stream = self._stream
        if stream is None:
            return ""
        try:
            stream.input_finished()
        except Exception:  # noqa: BLE001 - older runtimes without input_finished
            pass
        while self._recognizer.is_ready(stream):
            self._recognizer.decode_stream(stream)
            self.decode_calls += 1
        text = self.result()
        self._stream = None
        self._last_pcm = b""
        return text

    def transcribe_fresh(self, pcm: bytes, rate: int = STREAM_RATE) -> str:
        """One self-contained transcription: fresh stream, flushed tail."""
        self.reset()
        text = self.feed(pcm, rate)
        return self.finish() or text

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        return self.accept(pcm, rate)


def warm_sherpa_asr(model_dir: str | os.PathLike | None = None, *, num_threads: int = 2) -> bool:
    """Load the sherpa-onnx model/recognizer cache off the audio path.

    Returns False instead of raising when the runtime or model is missing, so a
    session can warm in the background and let push to talk report the real
    error when the user actually speaks.
    """
    try:
        SherpaOnnxStreamingASR(model_dir, num_threads=num_threads)
        return True
    except Exception:  # noqa: BLE001
        return False


@dataclass
class PttStreamStats:
    """Small EarlyStats-compatible surface for Session telemetry/tests."""

    started: int = 1
    used: int = 0
    wait_ms: float = 0.0


class SherpaPttTranscriber:
    """Streaming push-to-talk helper around ``SherpaOnnxStreamingASR``.

    ``feed(chunk)`` decodes incrementally and calls ``on_partial(text)`` when
    the text changes (at most once per ``min_interval_ms``); ``take()`` flushes
    the last frames and returns the final text, or None when nothing was heard
    so the caller can run its normal fallback path. It mirrors the small
    EarlyTranscriber surface Session already uses (feed/take/cancel/stats) and
    never persists audio.
    """

    def __init__(self, asr: SherpaOnnxStreamingASR, rate: int = 24000, *,
                 on_partial: Callable[[str], None] | None = None,
                 min_interval_ms: int = 80,
                 clock: Callable[[], float] = time.monotonic):
        self.asr = asr
        self.rate = int(rate)
        self.on_partial = on_partial
        self.min_interval_ms = max(0, int(min_interval_ms))
        self.clock = clock
        self.stats = PttStreamStats()
        self.partial_events = 0
        self._text = ""
        self._last_emitted = ""
        self._last_emit_at = -1e9
        self._closed = False
        self._lock = threading.Lock()
        asr.reset()

    @property
    def streamed_events(self) -> bool:
        return True

    def feed(self, chunk: bytes, audio: bytes | bytearray | Callable[[], bytes] | None = None) -> None:
        if self._closed:
            return
        with self._lock:
            if self._closed:
                return
            text = self.asr.feed(chunk, self.rate)
        self._text = text
        now = self.clock() * 1000.0
        if text and text != self._last_emitted and now - self._last_emit_at >= self.min_interval_ms:
            self._last_emitted = text
            self._last_emit_at = now
            self.partial_events += 1
            if self.on_partial is not None:
                self.on_partial(text)

    async def take(self) -> str | None:
        with self._lock:
            if self._closed:
                return None
            self._closed = True
            t0 = time.perf_counter()
            text = self.asr.finish() or self._text
            self.stats.wait_ms = (time.perf_counter() - t0) * 1000.0
        text = clean_transcript(text)
        if not text:
            return None
        self.stats.used += 1
        return text

    def cancel(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.asr.reset()


def local_asr_capabilities() -> dict[str, Any]:
    """Probe optional local ASR runtimes without importing/installing them.

    The V3 guide prefers local streaming ASR; this build keeps the existing
    ``STT`` path as the production adapter and reports optional runtimes
    truthfully instead of pretending they are installed.
    """
    import importlib.util
    import sys

    def has(name: str) -> bool:
        try:
            return importlib.util.find_spec(name) is not None
        except Exception:  # noqa: BLE001
            return False

    model = discover_sherpa_model() if has("sherpa_onnx") else None
    return {
        "streaming_pipeline": True,
        "existing_stt_protocol": True,
        "sherpa_onnx_installed": has("sherpa_onnx"),
        "sherpa_model_available": bool(model),
        "sherpa_model_dir": model["dir"] if model else None,
        "local_streaming_adapter": bool(has("sherpa_onnx") and model),
        "silero_vad_installed": has("silero_vad") or has("silero"),
        "sounddevice_installed": has("sounddevice"),
        "platform": sys.platform,
        "note": "WAV replay + existing STT adapter + optional sherpa-onnx streaming adapter are available; optional runtimes are probed, not auto-installed.",
    }


# ----------------------------------------------------------------- ingress queue


class BoundedAudioIngress:
    """Bound the capture callback: never await ASR inside the device callback.

    ``put_nowait`` drops the oldest pending chunk on overflow, flags the drop
    and asks the worker to report an error + reset the open utterance rather
    than feeding corrupted audio as speech.
    """

    def __init__(self, max_chunks: int = 64):
        self.max_chunks = max(4, int(max_chunks))
        self._q: deque[tuple[bytes, int]] = deque()
        self.overflowed = 0
        self._wake = asyncio.Event()

    def put_nowait(self, pcm: bytes, rate: int) -> bool:
        ok = True
        if len(self._q) >= self.max_chunks:
            self._q.popleft()
            self.overflowed += 1
            ok = False
        self._q.append((bytes(pcm), int(rate)))
        self._wake.set()
        return ok

    def take_overflow(self) -> int:
        n, self.overflowed = self.overflowed, 0
        return n

    async def get(self) -> tuple[bytes, int] | None:
        while True:
            if self._q:
                return self._q.popleft()
            self._wake.clear()
            await self._wake.wait()

    def close(self) -> None:
        self._q.clear()
        self._wake.set()

    def __len__(self) -> int:
        return len(self._q)


# ------------------------------------------------------------ incremental policy

_CORRECTION = (
    "不对", "不是", "不要", "别", "不用", "算了", "换一个", "换个", "先别",
    "actually", "no,", "no ", "not that", "don't", "do not", "never mind",
    "nevermind", "rather", "instead", "change that",
)
_READ_ONLY_PREP = (
    "read", "look", "check", "inspect", "find", "where", "what", "which",
    "读", "看", "检查", "找", "在哪", "是什么", "哪个",
)
_LOW_RISK_VISIBLE = (
    "open", "show", "focus", "switch", "打开", "显示", "切到", "切换到",
)
_HIGH_RISK = (
    "delete", "remove", "send", "submit", "pay", "purchase", "overwrite",
    "replace", "save", "删除", "移除", "发送", "提交", "支付", "付款", "覆盖", "保存", "替换",
)
_NEGATION = (
    "don't ", "do not ", "never ", "not ", "不要", "别", "不用", "不能", "禁止", "先别",
)


@dataclass(frozen=True)
class IncrementalDecision:
    kind: str
    allow_display: bool
    allow_prepare: bool
    allow_task: bool
    allow_side_effects: bool
    correction: bool = False
    negated: bool = False
    reason: str = ""


class IncrementalPolicy:
    """Conservative policy for acting before an utterance is final.

    ``partial``: display/prewarm only. ``stable``: read-only preparation only.
    ``final``: a task may be submitted, but side effects still need the normal
    gateway authorization/confirmation. Any correction/negation revokes
    preparation and forbids side effects.
    """

    def __init__(self, *, low_risk_visible: Iterable[str] = ()):
        self.low_risk_visible = tuple(s.casefold() for s in low_risk_visible)

    def decide(self, kind: str, text: str) -> IncrementalDecision:
        t = " ".join(str(text or "").split())
        low = t.casefold()
        correction = any(w in low for w in _CORRECTION)
        negated = any(w in low for w in _NEGATION)
        if kind == "partial":
            return IncrementalDecision(kind, True, False, False, False, correction, negated, "partial is display/prewarm only")
        if kind == "stable":
            prep = (not correction and not negated and any(w in low for w in _READ_ONLY_PREP)
                    and not any(w in low for w in _HIGH_RISK))
            return IncrementalDecision(
                kind, True, prep, False, False, correction, negated,
                "stable allows read-only preparation" if prep else "stable cannot prepare without explicit read-only intent",
            )
        if kind != "final":
            return IncrementalDecision(kind, kind in ("speech_started",), False, False, False, correction, negated, "non-transcript event")
        # final transcript: transcription is not permission.
        allow_task = bool(t) and not correction
        allow_side = allow_task and not negated and not any(w in low for w in _HIGH_RISK)
        return IncrementalDecision(
            kind, True, False, allow_task, allow_side, correction, negated,
            "final may delegate; guarded/high-risk actions still need confirmation" if allow_task else "correction or empty transcript",
        )


# ----------------------------------------------------------------- playback / barge-in


class PlaybackController:
    """TTS playback generations with cancellation and barge-in.

    Audio is written through an injected callback; a cancel bumps the
    generation, so a late callback result for an old response cannot play over
    the new one.
    """

    def __init__(self, writer: Callable[[bytes, str], Any] | None = None):
        self.writer = writer
        self.generation = 0
        self.active_response_id: str | None = None
        self.cancellations = 0
        self.played: list[tuple[str, int]] = []
        self._cancel_listener: Callable[[str | None], Any] | None = None

    @property
    def speaking(self) -> bool:
        return self.active_response_id is not None

    def on_cancel(self, cb: Callable[[str | None], Any] | None) -> None:
        self._cancel_listener = cb

    def begin(self, response_id: str) -> int:
        self.cancel(None, reason="superseded")
        self.generation += 1
        self.active_response_id = str(response_id)
        return self.generation

    def is_current(self, response_id: str, generation: int | None = None) -> bool:
        if self.active_response_id != response_id:
            return False
        return generation is None or generation == self.generation

    async def emit_audio(self, response_id: str, generation: int, pcm: bytes, label: str = "") -> bool:
        if not self.is_current(response_id, generation):
            return False
        self.played.append((response_id, generation))
        if self.writer is not None:
            r = self.writer(pcm, label)
            if inspect.isawaitable(r):
                await r
        return True

    def finish(self, response_id: str, generation: int | None = None) -> None:
        if self.is_current(response_id, generation):
            self.active_response_id = None

    def cancel(self, response_id: str | None = None, *, reason: str = "cancelled") -> bool:
        if self.active_response_id is None:
            return False
        if response_id is not None and self.active_response_id != response_id:
            return False
        old = self.active_response_id
        self.active_response_id = None
        self.generation += 1
        self.cancellations += 1
        if self._cancel_listener is not None:
            r = self._cancel_listener(old)
            if inspect.isawaitable(r):
                # Callers awaiting cancellation use cancel_async.
                pass
        return True

    async def cancel_async(self, response_id: str | None = None, *, reason: str = "cancelled") -> bool:
        if self.active_response_id is None:
            return False
        if response_id is not None and self.active_response_id != response_id:
            return False
        old = self.active_response_id
        self.active_response_id = None
        self.generation += 1
        self.cancellations += 1
        if self._cancel_listener is not None:
            r = self._cancel_listener(old)
            if inspect.isawaitable(r):
                await r
        return True


class EchoGuard:
    """Prevent assistant playback from being recognized as a user command.

    With a real AEC the device can keep full-duplex; without one (the default
    here) the guard runs half-duplex: microphone chunks arriving while
    playback is active are discarded and never reach VAD/ASR.
    """

    def __init__(self, playback: PlaybackController, *, mode: str = "half-duplex"):
        self.playback = playback
        self.mode = mode if mode in ("half-duplex", "full-duplex") else "half-duplex"
        self.shielded_chunks = 0

    def should_accept(self) -> bool:
        if self.mode == "half-duplex" and self.playback.speaking:
            self.shielded_chunks += 1
            return False
        return True


# -------------------------------------------------------------------- pipeline


class StreamingVoicePipeline:
    """VAD + utterance segmentation + ASR -> sequenced :class:`SpeechEvent`s."""

    def __init__(
        self,
        asr: Any,
        *,
        session_id: str,
        generation: int = 1,
        rate: int = STREAM_RATE,
        partial_interval_ms: int = 250,
        stable_after_ms: int = 500,
        vad: EnergyVAD | None = None,
        bus: SpeechEventBus | None = None,
        on_event: Callable[[SpeechEvent], Awaitable[None] | None] | None = None,
        echo_guard: EchoGuard | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_utterance_s: float = 20.0,
    ):
        self.asr = asr
        self.session_id = str(session_id or "session")
        self.generation = int(generation)
        self.rate = int(rate)
        self.partial_interval_ms = max(20, int(partial_interval_ms))
        self.stable_after_ms = max(0, int(stable_after_ms))
        self.vad = vad or EnergyVAD(rate=self.rate, max_utterance_s=max_utterance_s)
        self.bus = bus if bus is not None else SpeechEventBus()
        self.on_event = on_event
        self.echo_guard = echo_guard
        self.clock = clock
        self.on_speech_started: Callable[[], Any] | None = None
        self.events: list[SpeechEvent] = []
        self.started = False
        self.closed = False
        self.muted = False
        self.stt_errors = 0
        self._utterance_n = 0
        self._stream_ms = 0.0
        self._utt_id: str | None = None
        self._utt_start_ms = 0.0
        self._seq = 0
        self._last_partial_ms = -10**9
        self._last_partial_text = ""
        self._stable_text = ""
        self._stable_since_ms: float | None = None
        self._final_text: str | None = None
        self._final_emitted = False

    # ----------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Explicitly opt in to continuous listening."""
        if self.closed:
            raise RuntimeError("a closed voice session cannot be restarted")
        self.started = True

    def mute(self) -> None:
        self.muted = True

    def unmute(self) -> None:
        if not self.closed:
            self.muted = False

    def close(self) -> None:
        self.closed = True
        self.started = False
        self._reset_utterance()

    def bump_generation(self, generation: int | None = None) -> int:
        """Invalidate old-generation callbacks; in-flight events are dropped."""
        self.generation = int(generation) if generation is not None else self.generation + 1
        self._reset_utterance()
        return self.generation

    def device_lost(self, reason: str = "audio device disconnected") -> None:
        """Device failure: stop capture, report a sanitized error, never fake speech."""
        self.started = False
        self._emit("error", "", payload={"reason": str(reason)[:120]})
        self._reset_utterance()

    # ------------------------------------------------------------- events
    def _now_ms(self) -> float:
        return self.clock() * 1000.0

    def _emit(self, kind: str, text: str = "", *, payload: dict | None = None, utt_id: str | None = None,
              generation: int | None = None) -> SpeechEvent | None:
        gen = self.generation if generation is None else generation
        if self.closed or gen != self.generation:
            return None
        uid = utt_id if utt_id is not None else (self._utt_id or f"u{self._utterance_n:04d}")
        if kind in ("speech_started",):
            self._seq = 0
        if kind == "speech_started" and self._seq == 0:
            self._seq = 1
        elif kind not in ("error",) and self._seq == 0:
            self._seq = 1
        elif kind not in ("error",) and kind not in ("speech_started",):
            self._seq += 1
        event = SpeechEvent(
            session_id=self.session_id,
            utterance_id=uid,
            seq=self._seq if kind != "error" else max(1, self._seq),
            kind=kind,
            text=" ".join(str(text or "").split())[:4000],
            start_ms=int(round(self._utt_start_ms if kind != "error" else self._stream_ms)),
            end_ms=int(round(self._stream_ms)),
            generation=gen,
            monotonic_ms=self._now_ms(),
            payload=dict(payload or {}),
        )
        self.events.append(event)
        self.bus.push(event)
        if self.on_event is not None:
            r = self.on_event(event)
            # A sync callback is common for UI projection; async callbacks are
            # scheduled by the caller's loop without blocking audio input.
            if inspect.isawaitable(r):
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(r)
                except RuntimeError:
                    pass
        return event

    def _reset_utterance(self) -> None:
        self._utt_id = None
        self._seq = 0
        self._last_partial_ms = -10**9
        self._last_partial_text = ""
        self._stable_text = ""
        self._stable_since_ms = None
        self._final_text = None
        self._final_emitted = False
        try:
            if self.vad._active:
                self.vad.flush()
        except Exception:  # noqa: BLE001
            pass
        self.vad._buf = bytearray()
        self.vad._pre = []
        self.vad._active = False
        self.vad._voiced_samples = 0
        self.vad._silent_samples = 0
        self.vad._steady_samples = 0
        self.vad._steady_lo = 0.0
        self.vad._steady_hi = 0.0
        self.vad._peak_db = -120.0

    async def _transcribe(self, pcm: bytes) -> str:
        try:
            r = self.asr.transcribe(pcm, self.rate)
            if inspect.isawaitable(r):
                r = await r
            return clean_transcript(str(r or ""))
        except Exception as exc:  # noqa: BLE001 - an ASR failure is an event, not a crash
            self.stt_errors += 1
            self._emit("error", "", payload={"reason": f"asr_failed:{type(exc).__name__}"})
            return ""

    # -------------------------------------------------------------- process
    async def feed_chunk(self, pcm: bytes, rate: int | None = None, *, now_ms: float | None = None) -> list[SpeechEvent]:
        """Process one PCM16 chunk; returns the events emitted by this chunk."""
        before = len(self.events)
        if self.closed or not self.started or self.muted:
            return []
        if not pcm:
            return []
        src_rate = int(rate or self.rate)
        if src_rate != self.rate:
            try:
                pcm = resample(pcm, src_rate, self.rate)
            except Exception:  # noqa: BLE001
                self._emit("error", "", payload={"reason": "resample_failed"})
                return self.events[before:]
        if self.echo_guard is not None and not self.echo_guard.should_accept():
            # Playback echo window: drop this chunk entirely (half-duplex).
            return []
        monaural = array.array("h")
        monaural.frombytes(pcm[: len(pcm) // 2 * 2])
        self._stream_ms += (len(monaural) / float(self.rate)) * 1000.0
        now = self._now_ms() if now_ms is None else float(now_ms)
        gen = self.generation
        vad_events = self.vad.feed(pcm)
        for ve in vad_events:
            if gen != self.generation:
                return self.events[before:]
            if ve.kind == "start":
                self._utterance_n += 1
                self._utt_id = f"u{self._utterance_n:04d}"
                self._utt_start_ms = self._stream_ms
                self._seq = 0
                self._last_partial_ms = -10**9
                self._last_partial_text = ""
                self._stable_text = ""
                self._stable_since_ms = None
                self._final_emitted = False
                reset = getattr(self.asr, "reset", None)
                if callable(reset):
                    try:
                        reset()
                    except Exception:  # noqa: BLE001 - a reset failure must not kill the session
                        pass
                self._emit("speech_started")
                if self.on_speech_started is not None:
                    r = self.on_speech_started()
                    if inspect.isawaitable(r):
                        try:
                            asyncio.get_running_loop().create_task(r)
                        except RuntimeError:
                            pass
            elif ve.kind == "speech" and self._utt_id:
                if now - self._last_partial_ms >= self.partial_interval_ms:
                    uid = self._utt_id
                    text = await self._transcribe(bytes(self.vad.utterance() or ve.pcm))
                    if self.closed or not self._utt_id or self._utt_id != uid or gen != self.generation:
                        return self.events[before:]
                    if text and text != self._last_partial_text:
                        self._last_partial_text = text
                        self._stable_text = ""
                        self._stable_since_ms = now
                        self._last_partial_ms = now
                        self._emit("partial", text, utt_id=uid)
                    elif text and text == self._last_partial_text:
                        if self._stable_text != text:
                            self._stable_text = text
                            self._stable_since_ms = self._stable_since_ms if self._stable_since_ms is not None else now
                        if self._stable_since_ms is not None and now - self._stable_since_ms >= self.stable_after_ms:
                            self._stable_text = text
                            self._stable_since_ms = None  # one stable event per settled text
                            self._last_partial_ms = now
                            self._emit("stable", text, utt_id=uid)
            elif ve.kind == "end" and self._utt_id:
                uid = self._utt_id
                if not self._final_emitted:
                    text = await self._transcribe(bytes(ve.pcm))
                    if not self.closed and self._utt_id == uid and gen == self.generation:
                        self._final_emitted = True
                        self._final_text = text
                        self._emit("final", text, utt_id=uid)
                        self._emit("speech_ended", text, utt_id=uid)
                self._utt_id = None
                self._seq = 0
        return self.events[before:]


class ContinuousVoiceSession:
    """Explicit enable/mute/close lifecycle around the streaming pipeline."""

    def __init__(self, pipeline: StreamingVoicePipeline, playback: PlaybackController | None = None,
                 echo_guard: EchoGuard | None = None, ingress: BoundedAudioIngress | None = None):
        self.pipeline = pipeline
        self.playback = playback or PlaybackController()
        self.echo_guard = echo_guard or EchoGuard(self.playback)
        self.pipeline.echo_guard = self.echo_guard
        self.ingress = ingress if ingress is not None else BoundedAudioIngress()
        self.enabled = False
        self.closed = False
        self.device_error: str | None = None
        self.playback.on_cancel(self._on_playback_cancel)
        self.pipeline.on_speech_started = self.on_user_speech_started

    def _on_playback_cancel(self, response_id: str | None) -> None:
        # A cancelled response id no longer matches PlaybackController.is_current;
        # late audio chunks are rejected by emit_audio.
        return None

    def enable(self) -> None:
        if self.closed:
            raise RuntimeError("a closed voice session cannot be enabled")
        self.enabled = True
        self.pipeline.start()

    async def disable(self) -> None:
        self.enabled = False
        self.closed = True
        self.pipeline.close()
        self.ingress.close()
        if self.playback.speaking:
            await self.playback.cancel_async(reason="session closed")

    async def mute(self) -> None:
        self.pipeline.mute()
        self.ingress.close()
        if self.playback.speaking:
            await self.playback.cancel_async(reason="microphone muted")

    def unmute(self) -> None:
        if not self.enabled or self.closed:
            return
        self.pipeline.unmute()
        self.ingress = BoundedAudioIngress(self.ingress.max_chunks)

    def push_capture(self, pcm: bytes, rate: int) -> bool:
        """Capture callback entry: bounded, never awaits ASR."""
        if not self.enabled or self.closed or self.pipeline.muted:
            return False
        return self.ingress.put_nowait(pcm, rate)

    async def on_user_speech_started(self) -> bool:
        """Barge-in: stop old assistant playback when the user starts talking."""
        if self.playback.speaking:
            await self.playback.cancel_async(reason="barge_in")
            return True
        return False

    async def drain_ingress(self, *, max_chunks: int | None = None) -> list[SpeechEvent]:
        """Worker-side drain; detects ingress overflow and resets the utterance."""
        out: list[SpeechEvent] = []
        n = 0
        while len(self.ingress):
            if max_chunks is not None and n >= max_chunks:
                break
            item = await self.ingress.get()
            if item is None:
                break
            n += 1
            overflow = self.ingress.take_overflow()
            if overflow:
                # Capture lagged behind: reset the open utterance so truncated
                # audio is never presented as a clean transcript.
                self.pipeline.bump_generation()
                self.pipeline._emit("error", "", payload={"reason": "audio_queue_overflow"})
                out.extend(self.pipeline.events[-1:])
            out.extend(await self.pipeline.feed_chunk(item[0], item[1]))
        return out

    def device_lost(self, reason: str = "audio device disconnected") -> None:
        self.device_error = str(reason)[:120]
        self.enabled = False
        self.pipeline.device_lost(self.device_error)


async def feed_wav_replay(pipeline: StreamingVoicePipeline, pcm: bytes, rate: int = STREAM_RATE, *,
                        tail_silence_s: float = 0.8, chunk_ms: int = 30, realtime: bool = False) -> list[SpeechEvent]:
    """Feed mono PCM16 through a pipeline using the audio timeline as clock.

    Useful for deterministic replay tests and recorded-audio acceptance: the
    partial/stable schedule advances by audio time even when the replay is not
    wall-clock paced. ``realtime=True`` sleeps per chunk for a real-time-like run.
    """
    if rate != pipeline.rate:
        pcm = resample(pcm, rate, pipeline.rate)
    rate = pipeline.rate
    if tail_silence_s > 0:
        pcm = pcm + b"\x00\x00" * int(rate * tail_silence_s)
    step = max(2, int(rate * chunk_ms / 1000.0) * 2)
    out: list[SpeechEvent] = []
    stream_ms = 0.0
    for i in range(0, len(pcm), step):
        chunk = pcm[i:i + step]
        stream_ms += (len(chunk) // 2) / float(rate) * 1000.0
        out.extend(await pipeline.feed_chunk(chunk, rate, now_ms=stream_ms))
        if realtime:
            await asyncio.sleep(chunk_ms / 1000.0)
    return out


__all__ = [
    "BoundedAudioIngress",
    "ContinuousVoiceSession",
    "EchoGuard",
    "IncrementalDecision",
    "feed_wav_replay",
    "IncrementalPolicy",
    "PlaybackController",
    "ReplayAsr",
    "SHERPA_DEFAULT_REL",
    "SPEECH_EVENT_SCHEMA_VERSION",
    "SPEECH_KINDS",
    "SpeechEvent",
    "SpeechEventBus",
    "SherpaOnnxStreamingASR",
    "SherpaPttTranscriber",
    "PttStreamStats",
    "SttAdapter",
    "STREAM_RATE",
    "discover_sherpa_model",
    "StreamingVoicePipeline",
    "local_asr_capabilities",
    "warm_sherpa_asr",
]
