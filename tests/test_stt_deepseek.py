"""DeepSeek unified ASR adapter (`deepseek:asr`), per guide section 9.1.

No network here: requests go through an httpx MockTransport. The real endpoint
is checked separately by an opt-in script that never stores the key.
"""

import array
import asyncio
import io
import math
import wave
from unittest.mock import patch

import httpx
import pytest

from freefall.audio import stt as stt_mod
from freefall.audio.stt import AudioTooLong, DeepSeekTranscription, MissingSTTKey, make_stt
from freefall.config import Config

RATE = 16000


def tone(seconds, rate=RATE, amp=8000, freq=220):
    n = int(rate * seconds)
    return array.array("h", (int(amp * math.sin(2 * math.pi * freq * i / rate)) for i in range(n))).tobytes()


def silence(seconds, rate=RATE):
    return b"\x00\x00" * int(rate * seconds)


def mocked(handler):
    mock = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return patch.object(stt_mod, "client", return_value=mock)


def transcribe(rec, pcm, rate=RATE):
    async def run():
        return await rec.transcribe(pcm, rate)

    return asyncio.run(run())


def test_endpoint_uses_base_without_v1():
    rec = DeepSeekTranscription("k", "https://api.deepseek.com")
    assert rec.endpoint == "https://api.deepseek.com/v1/tools/asr"
    assert DeepSeekTranscription("k", "https://api.deepseek.com/v1").endpoint == "https://api.deepseek.com/v1/tools/asr"
    assert DeepSeekTranscription("k", "https://api.deepseek.com/v1/").endpoint == "https://api.deepseek.com/v1/tools/asr"


def test_request_is_multipart_file_with_bearer_and_no_language():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"text": "  open settings  "})

    with mocked(handler):
        rec = DeepSeekTranscription("secret-key", "https://api.deepseek.com")
        assert transcribe(rec, tone(0.2)) == "open settings"

    assert len(seen) == 1
    req = seen[0]
    assert req.method == "POST"
    assert str(req.url) == "https://api.deepseek.com/v1/tools/asr"
    assert req.headers["authorization"] == "Bearer secret-key"
    body = req.content
    assert b'name="file"' in body and b"filename=" in body
    assert b"RIFF" in body
    # DeepSeek has no model or language field: only the file part is sent.
    assert b'name="language"' not in body and b'name="model"' not in body
    assert b"secret-key" not in body


def test_wav_helper_is_16bit_mono_pcm_at_given_rate():
    pcm = tone(0.25, rate=24000)
    wav = stt_mod.pcm_to_wav(pcm, 24000)
    with wave.open(io.BytesIO(wav), "rb") as f:
        assert f.getnchannels() == 1
        assert f.getsampwidth() == 2
        assert f.getframerate() == 24000
        assert f.getnframes() == len(pcm) // 2
        assert f.readframes(f.getnframes()) == pcm


@pytest.mark.parametrize("seconds", [0.5, 2.0, 30.0])
def test_duration_is_recorded_in_the_uploaded_wav(seconds):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"text": "ok"})

    with mocked(handler):
        transcribe(DeepSeekTranscription("k", "https://api.deepseek.com"), tone(seconds, rate=24000), 24000)
    body = seen[0].content
    start = body.index(b"RIFF")
    wav = body[start : start + body[start:].index(b"\r\n--")] if b"\r\n--" in body[start:] else body[start:]
    with wave.open(io.BytesIO(wav), "rb") as f:
        assert f.getnchannels() == 1
        assert f.getsampwidth() == 2
        assert f.getframerate() == 24000
        assert abs(f.getnframes() / 24000 - seconds) <= 1 / 24000


def test_invalid_audio_is_refused_before_any_request():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"text": "ok"})

    rec = DeepSeekTranscription("k", "https://api.deepseek.com")
    with mocked(handler):
        with pytest.raises(ValueError, match="empty"):
            transcribe(rec, b"")
        with pytest.raises(ValueError, match="odd"):
            transcribe(rec, b"\x00\x01\x02")
        with pytest.raises(ValueError, match="too short"):
            transcribe(rec, tone(0.01))
        with pytest.raises(AudioTooLong, match="at most 120 s"):
            transcribe(rec, silence(120.5))
        with pytest.raises(AudioTooLong, match="at most 30 s"):
            transcribe(DeepSeekTranscription("k", "https://api.deepseek.com", max_seconds=30.0), silence(30.5))
    assert seen == []


def test_size_cap_is_enforced_before_upload():
    rec = DeepSeekTranscription("k", "https://api.deepseek.com", max_bytes=10_000)
    with pytest.raises(AudioTooLong):
        transcribe(rec, tone(1.0, rate=16000))
    assert rec.validate  # keep lint quiet about helper use


def test_errors_are_sanitized_without_key_or_raw_body():
    key = "sk-deepseek-secret-do-not-print"
    body = f'{{"error": {{"message": "bad key {key} for audio data"}}}}'
    with mocked(lambda req: httpx.Response(401, text=body)), pytest.raises(RuntimeError) as err:
        transcribe(DeepSeekTranscription(key, "https://api.deepseek.com"), tone(0.2))
    msg = str(err.value)
    assert msg.startswith("STT HTTP 401")
    assert key not in msg
    assert "audio data" not in msg or "[redacted]" in msg
    # A non-JSON gateway page is raw response text: keep only the status.
    with mocked(lambda req: httpx.Response(502, text="<html>secret proxy body sk-raw</html>")), pytest.raises(
        RuntimeError
    ) as err:
        transcribe(DeepSeekTranscription(key, "https://api.deepseek.com"), tone(0.2))
    assert str(err.value) == "STT HTTP 502"


def test_non_text_or_non_json_response_is_rejected():
    for response in (
        httpx.Response(200, json={"text": None}),
        httpx.Response(200, json={"text": 42}),
        httpx.Response(200, json={"text": ["a"]}),
        httpx.Response(200, json={}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[]),
    ):
        with mocked(lambda req, r=response: r), pytest.raises(ValueError, match="invalid ASR response"):
            transcribe(DeepSeekTranscription("k", "https://api.deepseek.com"), tone(0.2))


def test_missing_key_never_posts():
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, json={"text": "ok"})

    with mocked(handler), pytest.raises(MissingSTTKey, match="no API key for STT deepseek:asr"):
        transcribe(DeepSeekTranscription(None, "https://api.deepseek.com"), tone(0.2))
    assert seen == []


def test_make_stt_honours_configured_cap(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    cfg = Config()
    cfg.deepseek_stt_max_seconds = 30
    rec = make_stt("deepseek:asr", cfg)
    assert isinstance(rec, DeepSeekTranscription)
    assert rec.max_seconds == 30.0
    with pytest.raises(AudioTooLong, match="at most 30 s"):
        transcribe(rec, silence(30.5))
