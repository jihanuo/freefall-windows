"""V3 local streaming ASR adapter tests with the downloaded Apache-2.0
sherpa-onnx bilingual zh-en Zipformer model and its fixture WAVs.

Skipped when sherpa-onnx or the model is not installed on the machine (CI).
These are recorded-audio replay tests on the model repository's own public
fixture WAVs; they are not real-microphone or streaming-latency acceptance.
"""

from __future__ import annotations

import asyncio
import pathlib
import time

import pytest

from freefall.audio.sources import read_wav
from freefall.audio.streaming import (
    SherpaOnnxStreamingASR,
    SpeechEventBus,
    StreamingVoicePipeline,
    discover_sherpa_model,
    feed_wav_replay,
    local_asr_capabilities,
)
from freefall.audio.vad import EnergyVAD

MODEL = discover_sherpa_model()
CAPS = local_asr_capabilities()
pytestmark = pytest.mark.skipif(
    not CAPS.get("local_streaming_adapter") or MODEL is None,
    reason="sherpa-onnx adapter or bilingual streaming model not installed",
)


def _model_wav(name: str) -> pathlib.Path:
    return pathlib.Path(MODEL["dir"]) / name


def test_capabilities_report_local_sherpa_adapter_and_model():
    assert CAPS["sherpa_onnx_installed"] is True
    assert CAPS["sherpa_model_available"] is True
    assert CAPS["local_streaming_adapter"] is True
    assert pathlib.Path(CAPS["sherpa_model_dir"]).is_dir()
    assert pathlib.Path(MODEL["tokens"]).is_file()


def test_sherpa_adapter_streaming_accept_uses_prefix_updates():
    pcm, rate = read_wav(_model_wav("test_wavs/1.wav"))
    asr = SherpaOnnxStreamingASR(num_threads=2)
    first = asr.accept(pcm[: rate * 2 * 2], rate)  # first 2 seconds
    full = asr.accept(pcm, rate)
    assert asr.reset_calls == 0  # growing prefix does not reset the stream
    assert asr.decode_calls >= 1
    assert full and (first == "" or len(full) >= len(first))
    # A different/shorter buffer triggers a fresh utterance stream.
    other, _ = read_wav(_model_wav("test_wavs/2.wav"))
    asr.accept(other, rate)
    assert asr.reset_calls >= 1
    # Explicit reset clears the online stream.
    asr.reset()
    assert asr.reset_calls >= 2


def test_pipeline_replay_with_real_sherpa_model_emits_partial_stable_final():
    async def go():
        pcm, rate = read_wav(_model_wav("test_wavs/1.wav"))
        asr = SherpaOnnxStreamingASR(num_threads=2)
        bus = SpeechEventBus(maxlen=32)
        p = StreamingVoicePipeline(
            asr,
            session_id="replay_sherpa",
            generation=1,
            rate=16000,
            partial_interval_ms=300,
            stable_after_ms=600,
            vad=EnergyVAD(rate=16000, start_ms=90, hangover_ms=600, noise_escape_ms=0),
            bus=bus,
        )
        p.start()
        t0 = time.perf_counter()
        events = await feed_wav_replay(p, pcm, rate, tail_silence_s=0.8)
        wall = time.perf_counter() - t0
        kinds = [e.kind for e in events]
        assert kinds[0] == "speech_started"
        assert "partial" in kinds and "stable" in kinds
        assert kinds.count("final") == 1 and kinds.count("speech_ended") == 1
        final = next(e for e in events if e.kind == "final")
        assert final.text and len(final.text) >= 6
        assert ("ALWAYS" in final.text) or ("第一种" in final.text) or ("什么" in final.text)
        assert final.end_ms >= final.start_ms
        assert bus.drain()
        # Local CPU replay should process faster than real time on this machine;
        # this is a smoke observation, not a publication latency claim.
        audio_s = (len(pcm) // 2) / float(rate)
        assert wall < audio_s
        assert any(e.kind == "final" and e.payload == {} for e in events)
        assert any(e.kind == "error" for e in events) is False

    asyncio.run(go())


def test_pipeline_handles_multiple_utterances_and_resets_adapter():
    async def go():
        pcm1, rate = read_wav(_model_wav("test_wavs/2.wav"))
        pcm2, _ = read_wav(_model_wav("test_wavs/1.wav"))
        asr = SherpaOnnxStreamingASR(num_threads=2)
        p = StreamingVoicePipeline(
            asr,
            session_id="replay_multi",
            generation=2,
            rate=16000,
            partial_interval_ms=300,
            stable_after_ms=600,
            vad=EnergyVAD(rate=16000, start_ms=90, hangover_ms=600, noise_escape_ms=0),
        )
        p.start()
        e1 = await feed_wav_replay(p, pcm1, rate, tail_silence_s=0.8)
        e2 = await feed_wav_replay(p, pcm2, rate, tail_silence_s=0.8)
        finals = [e for e in e1 + e2 if e.kind == "final"]
        assert len(finals) >= 2
        assert all(f.text for f in finals)
        assert len({f.utterance_id for f in finals}) >= 2
        assert asr.reset_calls >= 2
        assert all(e.generation == 2 and e.session_id == "replay_multi" for e in e1 + e2)

    asyncio.run(go())
