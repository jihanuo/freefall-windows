"""V3 WP1 local TTS synthesis and cancellable playback tests.

Uses a deterministic fake synthesizer for cancellation tests and the real
Windows SAPI voice for a short local synthesis smoke test (no speaker playback,
temporary WAV removed)."""

from __future__ import annotations

import asyncio

import pytest

from freefall.audio.streaming import PlaybackController
from freefall.audio.tts import (
    SapiTts,
    SynthesisResult,
    TtsError,
    TtsPlaybackService,
    sanitize_speech_text,
)


def test_sapi_synthesizes_short_text_to_pcm_without_leaving_files():
    if not SapiTts.available():
        pytest.skip("Windows SAPI (pywin32) not available")
    tts = SapiTts()
    res = asyncio.run(tts.synthesize("你好，我是 Aivie。"))
    assert isinstance(res, SynthesisResult)
    assert res.engine == "sapi"
    assert res.sample_rate >= 8000 and len(res.pcm) > 4000
    assert res.duration_s == pytest.approx((len(res.pcm) // 2) / res.sample_rate, rel=1e-3)
    assert res.duration_s > 0.2


def test_text_is_sanitized_and_bounded():
    assert sanitize_speech_text("  hello\x00\nworld  ") == "hello world"
    with pytest.raises(TtsError):
        sanitize_speech_text("   ")
    with pytest.raises(TtsError):
        sanitize_speech_text(123)
    long = "a" * 900
    assert len(sanitize_speech_text(long)) == 500


def test_cancelled_response_never_plays_late_audio():
    async def go():
        gate = asyncio.Event()

        class SlowTts:
            async def synthesize(self, text):
                await gate.wait()
                return SynthesisResult(pcm=b"\x00\x00" * 100, sample_rate=22050, duration_s=0.01)

        played = []
        svc = TtsPlaybackService(SlowTts(), playback=PlaybackController(writer=lambda pcm, label: played.append(label)))
        task = asyncio.create_task(svc.speak("resp_old", "旧回答"))
        await asyncio.sleep(0)
        assert svc.playback.speaking
        assert await svc.barge_in() is True
        assert svc.playback.speaking is False
        gate.set()
        out = await task
        assert out["status"] == "cancelled" and played == []
        assert svc.cancelled == 1 and svc.emitted == 0

    asyncio.run(go())


def test_newer_response_supersedes_older_and_only_new_audio_plays():
    async def go():
        gate = asyncio.Event()

        class MixedTts:
            async def synthesize(self, text):
                if text == "old":
                    await gate.wait()
                return SynthesisResult(pcm=b"\x01\x00" * 10, sample_rate=22050, duration_s=0.02)

        played = []
        svc = TtsPlaybackService(MixedTts(), playback=PlaybackController(writer=lambda pcm, label: played.append(label)))
        old = asyncio.create_task(svc.speak("resp_1", "old"))
        await asyncio.sleep(0)
        new_out = await svc.speak("resp_2", "new")
        assert new_out["status"] == "played" and played == ["resp_2"]
        gate.set()
        old_out = await old
        assert old_out["status"] == "cancelled"
        assert played == ["resp_2"]  # late old answer never overwrites
        assert svc.playback.speaking is False

    asyncio.run(go())


def test_synthesis_error_is_reported_without_leaking_text_or_playing():
    async def go():
        class BoomTts:
            async def synthesize(self, text):
                raise RuntimeError("secret-ish synthesis failure")

        played = []
        svc = TtsPlaybackService(BoomTts(), playback=PlaybackController(writer=lambda pcm, label: played.append(label)))
        out = await svc.speak("r1", "say something")
        assert out["status"] == "error" and out["error"] == "RuntimeError"
        assert "secret" not in str(out)
        assert played == [] and svc.playback.speaking is False

    asyncio.run(go())
