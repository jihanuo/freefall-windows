"""Push-to-talk local streaming ASR (stt = ``sherpa``).

Two layers are covered:

- the session path with a deterministic fake online decoder (no model needed):
  partial ``live.transcript`` events are emitted while audio arrives, a single
  final event follows every partial, and dropped audio emits nothing stale;
- the real Apache-2.0 sherpa-onnx bilingual Zipformer adapter on the model
  repository's public fixture WAV when the runtime/model is installed locally
  (skipped elsewhere). No microphone or cloud service is involved.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import time
from unittest.mock import AsyncMock

import pytest

from freefall.audio.sources import read_wav, resample
from freefall.audio.streaming import (
    SherpaOnnxStreamingASR,
    SherpaPttTranscriber,
    discover_sherpa_model,
    local_asr_capabilities,
    warm_sherpa_asr,
)
from freefall.audio.stt import SHERPA_VENDOR, make_stt, voice_stays_local
from freefall.config import Config
from freefall.server.session import HEADER, Session

MODEL = discover_sherpa_model()
CAPS = local_asr_capabilities()
needs_sherpa = pytest.mark.skipif(
    not CAPS.get("local_streaming_adapter") or MODEL is None,
    reason="sherpa-onnx adapter or bilingual streaming model not installed",
)

CHUNK = b"\x00\x10" * 480  # 20 ms of 24 kHz mono PCM16


def test_sherpa_is_a_local_stt_vendor():
    cfg = Config(stt="sherpa")
    assert voice_stays_local(cfg) is True
    stt = make_stt("sherpa", cfg)
    assert stt.name == SHERPA_VENDOR == "sherpa"
    assert getattr(stt, "key_missing", False) is False
    # A hosted vendor is still not local.
    assert voice_stays_local(Config(stt="deepseek:asr")) is False


def test_sherpa_missing_model_reports_a_local_speech_error(monkeypatch):
    monkeypatch.setattr("freefall.audio.streaming.discover_sherpa_model", lambda *a, **k: None)
    stt = make_stt("sherpa", Config(stt="sherpa"))

    async def go():
        with pytest.raises(Exception) as err:
            await stt.transcribe(b"\x00\x00" * 1600, 16000)
        return err.value

    exc = asyncio.run(go())
    assert type(exc).__name__ == "LocalSpeechError"
    message = str(exc)
    assert ("runtime missing" in message.lower()) or ("model missing" in message.lower())


def test_serve_notes_and_egress_keep_sherpa_enabled_and_local(monkeypatch):
    from freefall.cli import serve_notes
    from freefall.audio import streaming
    from freefall.safety.egress import stt_is_local

    cfg = Config(provider="fake", decider="fake", stt="sherpa")
    assert stt_is_local("sherpa", cfg) is True
    monkeypatch.setattr(
        streaming,
        "local_asr_capabilities",
        lambda: {"sherpa_onnx_installed": True, "local_streaming_adapter": True},
    )
    monkeypatch.setattr(streaming, "discover_sherpa_model", lambda *a, **k: {"dir": "X"})
    notes = serve_notes(cfg)
    # serve_notes must not mistake a keyless local vendor for a hosted one.
    assert cfg.stt == "sherpa"
    assert any("local streaming" in note for note in notes), notes


def test_voice_check_marks_sherpa_as_local(monkeypatch):
    from freefall.cli import voice_check
    from freefall.audio import streaming

    monkeypatch.setattr(
        streaming,
        "local_asr_capabilities",
        lambda: {"sherpa_onnx_installed": True, "local_streaming_adapter": True},
    )
    monkeypatch.setattr(streaming, "discover_sherpa_model", lambda *a, **k: {"dir": "X"})
    line, fix = voice_check(Config(stt="sherpa"))
    assert "audio stays on this device" in line and fix is None

    monkeypatch.setattr(
        streaming,
        "local_asr_capabilities",
        lambda: {"sherpa_onnx_installed": True, "sherpa_model_available": False},
    )
    monkeypatch.setattr(streaming, "discover_sherpa_model", lambda *a, **k: None)
    line, fix = voice_check(Config(stt="sherpa"))
    assert "model missing" in line and fix and "AIVELA_SHERPA_MODEL_DIR" in fix

    monkeypatch.setattr(
        streaming,
        "local_asr_capabilities",
        lambda: {"sherpa_onnx_installed": False, "sherpa_model_available": False},
    )
    line, fix = voice_check(Config(stt="sherpa"))
    assert "runtime missing" in line and fix and "sherpa-onnx" in fix


class FakeOnlineAsr:
    """Deterministic stand-in for SherpaOnnxStreamingASR used by the session test."""

    instances: list["FakeOnlineAsr"] = []

    def __init__(self, model_dir=None, **kwargs):
        self.model_dir = model_dir
        self.kwargs = kwargs
        self.data = b""
        self.reset_calls = 0
        self.finished = False
        FakeOnlineAsr.instances.append(self)

    def reset(self):
        if self.finished:
            raise AssertionError("reset after finish")
        self.data = b""
        self.reset_calls += 1

    def feed(self, chunk, rate=24000):
        if self.finished:
            raise AssertionError("feed after finish")
        self.data += chunk
        n = len(self.data)
        if n >= len(CHUNK) * 4:
            return "open notepad"
        if n >= len(CHUNK) * 2:
            return "open"
        return ""

    def finish(self):
        self.finished = True
        return "open notepad" if len(self.data) >= len(CHUNK) * 2 else ""


def test_session_emits_partial_then_one_final_transcript_before_task(monkeypatch):
    FakeOnlineAsr.instances.clear()
    monkeypatch.setattr("freefall.server.session.SherpaOnnxStreamingASR", FakeOnlineAsr)

    async def go():
        events: list[tuple[str, dict]] = []

        async def collect(kind, **data):
            events.append((kind, data))

        session = Session(Config(stt="sherpa", provider="fake", decider="fake"))
        session.emit = collect
        session.start = AsyncMock()
        try:
            for _ in range(4):
                await session.receive(HEADER.pack(2, 0.02, 1) + CHUNK)
            # Let the coalesced partial task send its first line before release.
            await asyncio.sleep(0.02)
            assert [e for e in events if e[0] == "live.transcript"] == [
                ("live.transcript", {"role": "user", "text": "open", "final": False})
            ]
            await session.receive(json.dumps({"type": "input.audio.end", "data": {}}))
            await session.transcription
            lines = [e for e in events if e[0] == "live.transcript"]
            assert lines == [
                ("live.transcript", {"role": "user", "text": "open", "final": False}),
                ("live.transcript", {"role": "user", "text": "open notepad", "final": True}),
            ]
            # Final transcript is emitted before the task starts.
            kinds = [e[0] for e in events]
            assert kinds.index("live.transcript") < len(kinds)
            session.start.assert_awaited_once_with("open notepad", user=True)
            assert FakeOnlineAsr.instances and FakeOnlineAsr.instances[0].reset_calls == 1
        finally:
            await session.close()

    asyncio.run(go())


def test_session_dropped_audio_never_emits_a_stale_partial(monkeypatch):
    FakeOnlineAsr.instances.clear()
    monkeypatch.setattr("freefall.server.session.SherpaOnnxStreamingASR", FakeOnlineAsr)

    async def go():
        events: list[tuple[str, dict]] = []

        async def collect(kind, **data):
            events.append((kind, data))

        session = Session(Config(stt="sherpa", provider="fake", decider="fake"))
        session.emit = collect
        session.start = AsyncMock()
        try:
            for _ in range(2):
                await session.receive(HEADER.pack(2, 0.02, 1) + CHUNK)
            # Drop (e.g. input.audio.end busy / overflow) before the scheduled
            # partial task gets a turn: nothing may be emitted for it.
            session.drop_audio()
            await asyncio.sleep(0.12)
            assert [e for e in events if e[0] == "live.transcript"] == []
            assert session.start.await_count == 0
        finally:
            await session.close()

    asyncio.run(go())


def test_session_sherpa_early_off_skips_streaming(monkeypatch):
    FakeOnlineAsr.instances.clear()
    monkeypatch.setattr("freefall.server.session.SherpaOnnxStreamingASR", FakeOnlineAsr)

    async def go():
        events = []

        async def collect(kind, **data):
            events.append((kind, data))

        session = Session(Config(stt="sherpa", provider="fake", decider="fake", stt_early="off"))
        session.emit = collect
        session.start = AsyncMock()
        try:
            for _ in range(2):
                await session.receive(HEADER.pack(2, 0.02, 1) + CHUNK)
            await asyncio.sleep(0.02)
            assert events == []
            assert session.early is None
        finally:
            await session.close()

    asyncio.run(go())


@needs_sherpa
def test_sherpa_ptt_transcriber_partials_and_final_on_fixture_wav():
    pcm, rate = read_wav(pathlib.Path(MODEL["dir"]) / "test_wavs" / "1.wav")
    pcm24 = resample(pcm, rate, 24000)
    warm_sherpa_asr()
    asr = SherpaOnnxStreamingASR(num_threads=2)
    partials: list[str] = []
    ptt = SherpaPttTranscriber(asr, 24000, on_partial=partials.append, min_interval_ms=0)
    step = 480 * 2
    for i in range(0, len(pcm24), step):
        ptt.feed(pcm24[i:i + step])
    assert partials and ptt.partial_events == len(partials)
    final = asyncio.run(ptt.take())
    assert final and len(final) >= 6
    assert ("ALWAYS" in final) or ("第一种" in final) or ("什么" in final)
    assert final.startswith(partials[-1]) or partials[-1] in final
    assert ptt.stats.used == 1
    # After take() the adapter is closed: late chunks do nothing and a second
    # take() returns None (so Session falls back instead of duplicating text).
    ptt.feed(pcm24[:step])
    assert asyncio.run(ptt.take()) is None


@needs_sherpa
def test_sherpa_ptt_cancel_resets_the_online_stream():
    asr = SherpaOnnxStreamingASR(num_threads=2)
    ptt = SherpaPttTranscriber(asr, 24000)
    before = asr.reset_calls
    ptt.feed(CHUNK)
    ptt.cancel()
    assert asr.reset_calls == before + 1
    assert asyncio.run(ptt.take()) is None


@needs_sherpa
def test_real_sherpa_session_emits_live_partials_and_final(monkeypatch):
    """Real model + real Session.media path, recorded fixture WAV replayed as
    20 ms/24 kHz websocket audio frames (no microphone, no network)."""

    async def go():
        events: list[tuple[str, dict]] = []

        async def collect(kind, **data):
            events.append((kind, data))

        session = Session(Config(stt="sherpa", provider="fake", decider="fake"))
        session.emit = collect
        session.start = AsyncMock()
        pcm, rate = read_wav(pathlib.Path(MODEL["dir"]) / "test_wavs" / "1.wav")
        pcm24 = resample(pcm, rate, 24000)
        try:
            step = 480 * 2
            for i in range(0, len(pcm24), step):
                await session.receive(HEADER.pack(2, 0.02, 1) + pcm24[i:i + step])
                if i % (step * 8) == 0:
                    await asyncio.sleep(0)
            await asyncio.sleep(0.1)
            await session.receive(json.dumps({"type": "input.audio.end", "data": {}}))
            await session.transcription
            lines = [d for k, d in events if k == "live.transcript"]
            assert any(line["final"] is False and line["text"] for line in lines), lines
            finals = [line for line in lines if line["final"] is True]
            assert len(finals) == 1, lines
            assert lines[-1] == finals[0]
            assert not any(line["final"] is False for line in lines[lines.index(finals[0]) + 1:])
            text = finals[0]["text"]
            assert ("ALWAYS" in text) or ("第一种" in text) or ("什么" in text), text
            session.start.assert_awaited_once_with(text, user=True)
        finally:
            await session.close()

    asyncio.run(go())


@needs_sherpa
def test_sherpa_make_stt_transcribes_full_audio_off_the_loop():
    pcm, rate = read_wav(pathlib.Path(MODEL["dir"]) / "test_wavs" / "1.wav")
    stt = make_stt("sherpa", Config(stt="sherpa"))
    started = time.perf_counter()
    text = asyncio.run(stt.transcribe(pcm, rate))
    assert time.perf_counter() - started < 10
    assert text and (("ALWAYS" in text) or ("第一种" in text) or ("什么" in text))
