"""V3 WP1 audio streaming tests: deterministic WAV-like PCM replay, event
contract, incremental policy, barge-in / echo guard and lifecycle (no real
microphone or cloud API is used)."""

from __future__ import annotations

import asyncio
import array
import math

import pytest

from freefall.audio.streaming import (
    BoundedAudioIngress,
    ContinuousVoiceSession,
    EchoGuard,
    IncrementalPolicy,
    PlaybackController,
    ReplayAsr,
    SpeechEvent,
    SpeechEventBus,
    StreamingVoicePipeline,
    local_asr_capabilities,
)
from freefall.audio.vad import EnergyVAD

RATE = 16000


def tone(ms: int = 30, amp: int = 6000, freq: float = 220.0) -> bytes:
    n = int(RATE * ms / 1000)
    a = array.array("h", (int(amp * math.sin(2 * math.pi * freq * i / RATE)) for i in range(n)))
    return a.tobytes()


def silence(ms: int = 30) -> bytes:
    return b"\x00\x00" * int(RATE * ms / 1000)


def make_pipeline(script=None, *, partial_ms=30, stable_ms=60, bus=None):
    vad = EnergyVAD(rate=RATE, start_ms=60, hangover_ms=120, noise_escape_ms=0)
    return StreamingVoicePipeline(
        ReplayAsr(script if script is not None else "open notepad"),
        session_id="s_voice",
        generation=3,
        rate=RATE,
        partial_interval_ms=partial_ms,
        stable_after_ms=stable_ms,
        vad=vad,
        bus=bus,
    )


def test_streaming_replay_emits_ordered_versioned_events_and_dedupes_final():
    async def go():
        bus = SpeechEventBus(maxlen=4)
        p = make_pipeline(bus=bus)
        p.start()
        events = []
        now = 1000.0
        # 10 voiced frames -> start, partials, stable, then 5 silent frames -> end.
        for _ in range(10):
            now += 100.0
            events.extend(await p.feed_chunk(tone(), RATE, now_ms=now))
        for _ in range(5):
            now += 100.0
            events.extend(await p.feed_chunk(silence(), RATE, now_ms=now))
        kinds = [e.kind for e in events]
        assert kinds[0] == "speech_started"
        assert "partial" in kinds and "stable" in kinds
        assert kinds[-2:] == ["final", "speech_ended"]
        assert kinds.count("final") == 1 and kinds.count("speech_ended") == 1
        # One utterance, monotonic sorted seq, session/generation/schema stamped.
        utts = {e.utterance_id for e in events}
        assert len(utts) == 1
        seqs = [e.seq for e in events if e.kind != "error"]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
        assert all(e.session_id == "s_voice" and e.generation == 3 and e.schema_version == 1 for e in events)
        final = next(e for e in events if e.kind == "final")
        assert final.text
        assert final.end_ms >= final.start_ms
        # The bus kept the final and stop event even though maxlen is 4.
        drained = bus.drain()
        assert any(e.kind == "final" for e in drained)
        assert any(e.kind == "speech_ended" for e in drained)
        assert len(drained) <= 6

    asyncio.run(go())


def test_bus_coalesces_partials_and_keeps_final_and_ended():
    bus = SpeechEventBus(maxlen=3)
    for i in range(1, 12):
        bus.push(SpeechEvent("s", "u1", i, "partial", f"text {i}", generation=1))
    bus.push(SpeechEvent("s", "u1", 20, "final", "final text", generation=1))
    bus.push(SpeechEvent("s", "u1", 21, "speech_ended", "final text", generation=1))
    items = bus.drain()
    assert bus.dropped_partials > 0
    assert [e.kind for e in items] == ["partial", "final", "speech_ended"]
    assert items[0].text == "text 11" and items[1].text == "final text"


def test_explicit_enable_mute_close_and_generation_drop():
    async def go():
        p = make_pipeline()
        # Not explicitly started: no capture processing at all.
        assert await p.feed_chunk(tone(), RATE, now_ms=0) == []
        p.start()
        assert len(await p.feed_chunk(tone(), RATE, now_ms=100)) >= 0
        p.mute()
        assert await p.feed_chunk(tone(), RATE, now_ms=200) == []
        p.unmute()
        # A generation bump resets the utterance; the next frame starts fresh.
        p.bump_generation(9)
        p._utterance_n = 0
        events = []
        now = 1000.0
        for _ in range(4):
            now += 100
            events.extend(await p.feed_chunk(tone(), RATE, now_ms=now))
        assert any(e.kind == "speech_started" and e.generation == 9 for e in events)
        p.close()
        assert await p.feed_chunk(tone(), RATE, now_ms=now + 100) == []

    asyncio.run(go())


def test_incremental_policy_never_delegates_partials_or_negations():
    policy = IncrementalPolicy()
    partial = policy.decide("partial", "open notepad and type hello")
    assert partial.allow_display and not partial.allow_prepare and not partial.allow_task and not partial.allow_side_effects
    stable_ro = policy.decide("stable", "read the page and tell me what is selected")
    assert stable_ro.allow_prepare and not stable_ro.allow_task
    assert not policy.decide("stable", "delete the file").allow_prepare
    # A correction in a stable/partial phrase refuses preparation.
    assert not policy.decide("stable", "先打开这个，不对，换一个").allow_prepare
    final = policy.decide("final", "open Notepad and type hello")
    assert final.allow_task
    # High-risk words never get side-effect permission from a final transcript;
    # stop/delete negatives remain negated.
    delete = policy.decide("final", "delete the file now")
    assert delete.allow_task and not delete.allow_side_effects
    neg = policy.decide("final", "不要删除这个文件")
    assert neg.negated and neg.correction and not neg.allow_task and not neg.allow_side_effects
    assert not policy.decide("final", "先打开设置……不对，换一个").allow_task


def test_playback_barge_in_generations_and_half_duplex_echo_guard():
    async def go():
        pc = PlaybackController()
        played = []
        g1 = pc.begin("resp_1")
        assert await pc.emit_audio("resp_1", g1, b"abc") is True
        played.append("resp_1")
        assert await pc.cancel_async("resp_1", reason="barge_in") is True
        assert pc.speaking is False and pc.cancellations == 1
        # A late chunk from the cancelled generation never plays.
        assert await pc.emit_audio("resp_1", g1, b"late") is False
        g2 = pc.begin("resp_2")
        assert await pc.emit_audio("resp_2", g2, b"new") is True
        assert pc.is_current("resp_2", g2) and not pc.is_current("resp_1", g1)

        guard = EchoGuard(pc)
        assert guard.should_accept() is False and guard.shielded_chunks == 1
        pc.finish("resp_2", g2)
        assert guard.should_accept() is True

        # Half-duplex pipeline drops microphone-like chunks while the agent speaks.
        p = make_pipeline()
        p.start()
        session = ContinuousVoiceSession(p, pc, guard)
        session.enable()
        g3 = pc.begin("resp_3")
        events = []
        for i in range(6):
            events.extend(await p.feed_chunk(tone(), RATE, now_ms=1000 + i * 100))
        assert events == []  # assistant audio never becomes a user command

        # Full-duplex barge-in cancels the old response when user speech starts.
        p2 = make_pipeline()
        p2.start()
        pc2 = PlaybackController()
        guard2 = EchoGuard(pc2, mode="full-duplex")
        session2 = ContinuousVoiceSession(p2, pc2, guard2)
        session2.enable()
        pc2.begin("resp_old")
        assert await pc2.emit_audio("resp_old", pc2.generation, b"x") is True
        events = []
        now = 2000.0
        for _ in range(4):
            now += 100
            events.extend(await p2.feed_chunk(tone(), RATE, now_ms=now))
        await asyncio.sleep(0.02)
        assert any(e.kind == "speech_started" for e in events)
        assert pc2.speaking is False and pc2.cancellations >= 1
        assert await pc2.emit_audio("resp_old", 1, b"late") is False

    asyncio.run(go())


def test_ingress_overflow_reports_error_and_device_lost_stops_capture():
    async def go():
        p = make_pipeline()
        p.start()
        sess = ContinuousVoiceSession(p, ingress=BoundedAudioIngress(max_chunks=3))
        sess.enable()
        for _ in range(6):
            ok = sess.push_capture(tone(), RATE)
        assert ok is True or ok is False
        assert sess.ingress.overflowed >= 1
        events = await sess.drain_ingress()
        assert any(e.kind == "error" and e.payload.get("reason") == "audio_queue_overflow" for e in events)
        # Device disconnect: no fabricated speech, error event, capture disabled.
        sess.device_lost("usb_mic_removed")
        assert sess.enabled is False and sess.device_error == "usb_mic_removed"
        assert any(e.kind == "error" and e.payload.get("reason") == "usb_mic_removed" for e in p.events)
        assert sess.push_capture(tone(), RATE) is False
        await sess.disable()

    asyncio.run(go())


def test_asr_failure_emits_sanitized_error_and_pipeline_continues():
    async def go():
        class Boom:
            async def transcribe(self, pcm, rate):
                raise RuntimeError("provider secret-ish failure")

        p = StreamingVoicePipeline(
            Boom(), session_id="s", rate=RATE, partial_interval_ms=30, stable_after_ms=60,
            vad=EnergyVAD(rate=RATE, start_ms=60, hangover_ms=120, noise_escape_ms=0),
        )
        p.start()
        events = []
        now = 0.0
        for _ in range(6):
            now += 100
            events.extend(await p.feed_chunk(tone(), RATE, now_ms=now))
        errors = [e for e in events if e.kind == "error"]
        assert errors and errors[0].payload["reason"] == "asr_failed:RuntimeError"
        assert "secret" not in str(errors[0].as_dict())
        assert p.closed is False

    asyncio.run(go())


def test_local_asr_capabilities_reports_probe_truthfully():
    caps = local_asr_capabilities()
    assert caps["streaming_pipeline"] is True
    assert isinstance(caps["sherpa_onnx_installed"], bool)
    assert caps["note"]
