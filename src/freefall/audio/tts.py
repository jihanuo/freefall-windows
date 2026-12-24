"""V3 WP1 — local text-to-speech synthesis and cancellable playback.

Uses the built-in Windows SAPI voice through pywin32 to synthesize a short
response to an in-memory PCM buffer (temporary WAV deleted immediately; no raw
audio is retained). Playback is coordinated with ``PlaybackController`` so a
cancelled/superseded answer cannot play late, and ``ContinuousVoiceSession``'s
half-duplex echo guard prevents the synthesised voice from being captured as a
user command when no AEC is wired.

Text is sanitized and bounded; this module never reads API keys, logs the
spoken text, or plays audio by itself unless a writer callback is supplied.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import threading
import wave
from dataclasses import dataclass
from typing import Any, Callable

from .streaming import PlaybackController

MAX_TTS_CHARS = 500
SAPI_RATE = 22050


class TtsError(RuntimeError):
    """Synthesis failed or is unavailable (message is safe to show)."""


@dataclass(frozen=True)
class SynthesisResult:
    pcm: bytes
    sample_rate: int
    duration_s: float
    voice: str = ""
    engine: str = "sapi"


def sanitize_speech_text(text: Any, limit: int = MAX_TTS_CHARS) -> str:
    if not isinstance(text, str):
        raise TtsError("text must be a string")
    cleaned = "".join(ch if ch.isprintable() else " " for ch in text)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        raise TtsError("text is empty")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip()
    return cleaned


class SapiTts:
    """Windows SAPI synthesis to PCM16 mono via a short-lived STA thread."""

    engine = "sapi"

    def __init__(self, *, voice: str | None = None, rate: int = 0, volume: int = 100):
        self.voice = voice
        self.rate = max(-10, min(10, int(rate)))
        self.volume = max(0, min(100, int(volume)))

    @staticmethod
    def available() -> bool:
        if os.name != "nt":
            return False
        try:
            import win32com.client  # noqa: F401
            import pythoncom  # noqa: F401
            return True
        except Exception:  # noqa: BLE001
            return False

    def synthesize_sync(self, text: str, *, voice: str | None = None) -> SynthesisResult:
        phrase = sanitize_speech_text(text)
        if not self.available():
            raise TtsError("Windows SAPI (pywin32) is not available in this interpreter")
        try:
            import pythoncom
            import win32com.client
        except Exception as exc:  # noqa: BLE001
            raise TtsError("Windows SAPI (pywin32) is not available in this interpreter") from exc
        result: dict[str, Any] = {}

        def work() -> None:
            tmp = None
            com_ready = False
            try:
                pythoncom.CoInitialize()
                com_ready = True
                sapi = win32com.client.Dispatch("SAPI.SpVoice")
                sapi.Rate = self.rate
                sapi.Volume = self.volume
                chosen = voice or self.voice
                if chosen:
                    for v in sapi.GetVoices():
                        if str(v.GetDescription()) == chosen:
                            sapi.Voice = v
                            break
                stream = win32com.client.Dispatch("SAPI.SpFileStream")
                fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
                # SAFT22kHz16BitMono = 22: 22050 Hz, 16-bit mono PCM.
                fmt.Type = 22
                stream.Format = fmt
                fd, path = tempfile.mkstemp(prefix="aivela-tts-", suffix=".wav")
                os.close(fd)
                tmp = path
                stream.Open(path, 3, False)  # SSFMCreateForWrite
                sapi.AudioOutputStream = stream
                sapi.Speak(phrase, 0)  # SVSFDefault: synchronously to the file stream
                stream.Close()
                with wave.open(path, "rb") as w:
                    if w.getsampwidth() != 2 or w.getnchannels() != 1:
                        raise TtsError("SAPI produced an unexpected audio format")
                    rate = int(w.getframerate())
                    frames = w.readframes(w.getnframes())
                if not frames:
                    raise TtsError("SAPI produced empty audio")
                result["pcm"] = frames
                result["rate"] = rate
                result["duration"] = (len(frames) // 2) / float(rate)
                result["voice"] = chosen or "default"
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc
            finally:
                if tmp:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                if com_ready:
                    try:
                        pythoncom.CoUninitialize()
                    except Exception:  # noqa: BLE001
                        pass

        t = threading.Thread(target=work, name="aivela-sapi-tts", daemon=True)
        t.start()
        t.join(timeout=20.0)
        if t.is_alive():
            raise TtsError("SAPI synthesis timed out")
        if "error" in result:
            exc = result["error"]
            if isinstance(exc, TtsError):
                raise exc
            raise TtsError(f"SAPI synthesis failed: {type(exc).__name__}")
        return SynthesisResult(
            pcm=result["pcm"], sample_rate=int(result["rate"]),
            duration_s=float(result["duration"]), voice=str(result.get("voice") or ""),
            engine="sapi",
        )

    async def synthesize(self, text: str, *, voice: str | None = None) -> SynthesisResult:
        return await asyncio.to_thread(self.synthesize_sync, text, voice=voice)

    async def synthesize_async(self, text: str) -> SynthesisResult:
        return await self.synthesize(text)


class TtsPlaybackService:
    """Synthesize and emit one response with generation cancellation.

    ``writer(pcm, label)`` receives the PCM only when the response is still
    current; a cancelled or superseded synthesis never writes audio. The writer
    may be replaced by tests to record output without playing sound.
    """

    def __init__(self, tts: Any, *, playback: PlaybackController | None = None,
                 writer: Callable[[bytes, str], Any] | None = None):
        self.tts = tts
        self.playback = playback or PlaybackController(writer=writer)
        if writer is not None:
            self.playback.writer = writer
        self.synthesized = 0
        self.cancelled = 0
        self.emitted = 0

    async def speak(self, response_id: str, text: str) -> dict:
        rid = str(response_id or "").strip()
        if not rid:
            raise TtsError("speak needs a response_id")
        phrase = sanitize_speech_text(text)
        generation = self.playback.begin(rid)
        try:
            result = await self.tts.synthesize(phrase)
        except Exception as exc:  # noqa: BLE001
            self.playback.finish(rid, generation)
            self.cancelled += 1
            self.playback.cancel(rid, reason="synthesis failed")
            return {"status": "error", "response_id": rid, "error": type(exc).__name__}
        self.synthesized += 1
        if not self.playback.is_current(rid, generation):
            self.cancelled += 1
            return {"status": "cancelled", "response_id": rid, "generation": generation}
        emitted = await self.playback.emit_audio(rid, generation, result.pcm, label=rid)
        self.playback.finish(rid, generation)
        if emitted:
            self.emitted += 1
            return {
                "status": "played", "response_id": rid, "generation": generation,
                "sample_rate": result.sample_rate, "duration_s": round(result.duration_s, 3),
                "engine": result.engine,
            }
        self.cancelled += 1
        return {"status": "cancelled", "response_id": rid, "generation": generation}

    async def barge_in(self, *, reason: str = "barge_in") -> bool:
        return await self.playback.cancel_async(reason=reason)

    async def stop(self) -> bool:
        return await self.playback.cancel_async(reason="stopped")


__all__ = [
    "MAX_TTS_CHARS",
    "SAPI_RATE",
    "SapiTts",
    "SynthesisResult",
    "TtsError",
    "TtsPlaybackService",
    "sanitize_speech_text",
]
