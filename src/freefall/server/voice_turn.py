"""Owner-only PTT framing. An embedding runtime owns all task decisions.

A bare Freefall session never installs this handler or advertises bound PTT.
Only the session's transcriber produces text. No client final or model tool
can manufacture a trusted utterance.
"""
from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass

from ..audio.utterance import clean_transcript, heard_speech
from ..audio.vad import EnergyVAD


_ID = re.compile(r"[a-zA-Z0-9_.-]{1,96}")
_ALLOWED = {
    "utterance_id", "command_id", "source", "intent", "session_generation", "task_id", "revision",
    "draft", "scope", "mode", "anchor_id", "audio_seq_begin", "pointer_xy", "started_ms",
}


def _id(value):
    return isinstance(value, str) and bool(_ID.fullmatch(value))


def _number(value):
    return type(value) in (float, int) and abs(value) <= 2**53 and math.isfinite(value)


@dataclass
class Recording:
    request: dict
    ticket: object
    phase: str = "recording"
    seq: int = 0
    next_frame: int | None = None
    invalid: bool = False
    live_identity: object = None
    live_agent: object = None
    partial_numbers: tuple = ()
    hint_task: asyncio.Task | None = None
    hint_bytes: int = 0


class BoundTurns:
    def __init__(self, session, router):
        self.s = session
        self.router = router
        self.current: Recording | None = None
        self.used: set[str] = set()
        self.commands: set[str] = set()
        self.generation: int | None = None
        self.bound_media = False
        # Only an in-process capture integration can supply this adapter.
        # A provider event, WebSocket option or raw microphone is insufficient.
        self.live_source = None
        self.vad = EnergyVAD(rate=24000)
        self.live_seq = None
        self.live_identity = None

    def live_ready(self):
        """A stable capture/echo proof, local ASR and host-owned IDs are required."""
        try:
            source = self.live_source
            return bool(source is not None and self.s.owner and self.s.live is not None
                        and source.authorized(self.s.live) is True and source.identity() is not None
                        and callable(source.clean) and callable(source.transcribe_local)
                        and callable(source.reserve))
        except Exception:
            return False

    def reset_live(self):
        if self.current and self.current.live_agent is not None:
            self.abort()
        self.vad = EnergyVAD(rate=24000)
        self.live_seq = self.live_identity = None

    def feed_live(self, seq, pcm):
        """Local VAD is authoritative. Never accept a provider's proposed words or timing."""
        source = self.live_source
        if source is None:
            return
        try:
            if not self.live_ready() or self.live_seq not in (None, seq):
                if source is self.s.live and callable(getattr(source, "revoke", None)):
                    source.revoke()
                self.reset_live()
                return
            identity = source.identity()
            if self.live_identity not in (None, identity):
                if source is self.s.live and callable(getattr(source, "revoke", None)):
                    source.revoke()
                self.reset_live()
                return
            self.live_identity, self.live_seq = identity, (seq + 1) & 0xffffffff
            clean = source.clean(pcm)
            if not isinstance(clean, bytes) or len(clean) != len(pcm) or len(clean) > 48000:
                raise ValueError("unverified audio")
            if source.identity() != identity or not self.live_ready():
                raise ValueError("capture identity changed")
            for event in self.vad.feed(clean, emit_speech=False):
                if event.kind == "start":
                    if self.current:
                        self.reset_live()
                        return
                    data = source.reserve()
                    self.validate(data, source="live")
                    gen = self._generation(data)
                    uid, cid = data["utterance_id"], data["command_id"]
                    idle = (data["intent"] == "enqueue" and data["task_id"] is None
                            and data["revision"] is None and source is self.s.live
                            and getattr(source, "allow_idle", False) is True)
                    if (not _id(uid) or uid in self.used or cid in self.commands or len(self.used) >= 8192
                            or (data["intent"] != "revise" and not idle)
                            or not self.router.entry._capabilities()["live_steer_v1"]):
                        raise ValueError("unbound Live utterance")
                    self.used.add(uid)
                    self.commands.add(cid)
                    ticket, hold = self.router.begin(data)
                    self.generation = gen
                    self.current = Recording(data, ticket, live_identity=identity, live_agent=self.s.live)
                    self.s.live.local_barge_in()
                    asyncio.create_task(self._live_hold(self.current, hold))
                elif event.kind == "end" and self.current and self.current.live_agent is self.s.live:
                    if len(event.pcm) >= 48000 * self.vad.max_utterance_s:
                        raise ValueError("Live utterance too long")
                    self._preview(self.current, None)
                    self.current.phase = "transcribing"
                    self.s.transcription = asyncio.create_task(self.finish(self.current, event.pcm, None))
            turn = self.current
            if (turn and turn.live_agent is self.s.live and turn.phase == "recording"
                    and callable(getattr(source, "preview_local", None))
                    and (not turn.hint_task or turn.hint_task.done())):
                sample = self.vad.utterance()
                if len(sample) - turn.hint_bytes >= 9600:
                    turn.hint_bytes = len(sample)
                    turn.hint_task = asyncio.create_task(self._live_partial(turn, source, sample))
            return clean
        except Exception:
            self.reset_live()
            return None

    async def _live_partial(self, turn, source, sample):
        """Local-only provisional text. Provider transcripts cannot drive actions."""
        try:
            async with asyncio.timeout(0.6):
                text = await source.preview_local(sample)
            if (self.current is turn and turn.live_agent is self.s.live and turn.phase == "recording"
                    and self.live_source is source and self.live_ready()
                    and source.identity() == turn.live_identity and isinstance(text, str) and text.strip()):
                await self.partial(text)
                clause = getattr(source, "clause", None)
                if clause is not None and self.current is turn:
                    async with asyncio.timeout(1.5):
                        await clause.consider(text, sample)
        except Exception:
            if self.current is turn:
                self._preview(turn, None)

    async def _live_hold(self, turn, hold):
        if self.current is turn:
            try:
                await self.s.emit("live.activity", who="agent", active=False, interrupted=True)
                if self.current is turn:
                    await self.s.emit("turn.hold", utterance_id=turn.request["utterance_id"],
                                      task_id=turn.request["task_id"], revision=turn.request["revision"], **hold)
            except Exception:
                if self.current is turn:
                    self.reset_live()

    def snapshot(self):
        turn = self.current
        if not turn:
            return None
        return {key: turn.request.get(key) for key in (
            "utterance_id", "task_id", "revision", "intent", "command_id", "source"
        )} | {"phase": turn.phase, "seq": turn.seq}

    def _generation(self, data):
        value = data.get("session_generation")
        if type(value) is not int or value < 1 or self.generation not in (None, value):
            raise ValueError("invalid voice generation")
        return value

    async def receive(self, kind, data):
        if not self.s.owner or getattr(self.s, "closed", False):
            raise ValueError("owner unavailable")
        if kind == "input.takeover":
            if set(data) - {"task_id", "revision", "session_generation", "reason"}:
                raise ValueError("unexpected takeover fields")
            gen = self._generation(data)
            self.router.takeover(data)
            if self.current:
                self._preview(self.current, None)
            self.generation = gen
            return
        uid = data.get("utterance_id")
        if not _id(uid):
            raise ValueError("invalid utterance id")
        if kind == "input.turn.begin":
            self.bound_media = True
            if uid in self.used:
                return  # no second hold, no second admission
            try:
                gen = self._generation(data)
                self.validate(data)
                if len(self.used) >= 8192 or data["command_id"] in self.commands:
                    raise ValueError("command unavailable")
                self.used.add(uid)
                self.commands.add(data["command_id"])
                if (self.current or getattr(self.s, "live", None) is not None
                        or (self.s.transcription and not self.s.transcription.done())):
                    raise ValueError("microphone already owned")
                self.s.drop_audio()
                self.s.audio_overflow = False
                ticket, hold = self.router.begin(data)
            except Exception:
                await self.s.emit("turn.transcript", utterance_id=uid, seq=1, kind="error", text="",
                                  outcome="rejected", error="turn unavailable")
                return
            self.generation = gen
            self.current = Recording(data, ticket, next_frame=data.get("audio_seq_begin"))
            await self.s.emit("turn.hold", utterance_id=uid, task_id=data.get("task_id"),
                              revision=data.get("revision"), **hold)
            return
        if set(data) != {"utterance_id"}:
            raise ValueError("unexpected voice completion fields")
        turn = self.current
        if not turn or uid != turn.request["utterance_id"]:
            return
        if kind == "input.turn.cancel":
            if turn.phase == "submitting" and getattr(turn.ticket, "consumed", False):
                return  # this is now a task command, not a recording to cancel
            self.abort()
            await self.emit(turn, "error", "", outcome="cancelled")
        elif kind == "input.turn.end" and turn.phase == "recording":
            if turn.invalid or self.s.audio_overflow or not self.s.audio:
                self.abort()
                await self.emit(turn, "error", "", outcome="rejected", error="invalid or empty audio")
                return
            self._preview(turn, None)
            turn.phase = "transcribing"
            pcm = bytes(self.s.audio)
            early, self.s.early = self.s.early, None
            self.s.audio.clear()
            self.s.transcription = asyncio.create_task(self.finish(turn, pcm, early))

    def validate(self, d, *, source="ptt"):
        pointer = d.get("pointer_xy")
        if (set(d) - _ALLOWED or not _id(d.get("command_id")) or d.get("source") != source
                or not {"task_id", "revision", "audio_seq_begin"} <= d.keys()
                or d.get("intent") not in ("revise", "enqueue") or type(d.get("draft")) is not bool
                or d.get("scope") != (self.s.target_app or "") or d.get("mode") != self.s.mode
                or (d.get("anchor_id") is not None and not _id(d["anchor_id"]))
                or type(d["audio_seq_begin"]) is not int or not 0 <= d["audio_seq_begin"] <= 0xffffffff
                or (pointer is not None and (not isinstance(pointer, list) or len(pointer) != 2
                                              or not all(_number(v) for v in pointer)))
                or ("started_ms" in d and (type(d["started_ms"]) is not int or d["started_ms"] < 0))):
            raise ValueError("invalid voice binding")
        self.s.validate_mode(d["mode"])

    def accept_frame(self, seq, payload):
        turn = self.current
        if not turn or turn.phase != "recording" or turn.invalid:
            return False
        if not payload or len(payload) % 2 or turn.next_frame not in (None, seq):
            turn.invalid = True
            self._preview(turn, None)
            self.s.drop_audio()
            return False
        turn.next_frame = (seq + 1) & 0xffffffff
        return True

    async def emit(self, turn, kind, text, **fields):
        turn.seq += 1
        if turn.live_agent is not None and turn.live_agent is self.s.live and kind in ("partial", "final"):
            # Native PTT events require a client-issued turn ID. Live subtitles
            # travel on the existing user transcript lane instead.
            await self.s.emit("live.transcript", role="user", text=text, final=kind == "final")
            if self.current is not turn:
                return
        await self.s.emit("turn.transcript", utterance_id=turn.request["utterance_id"],
                          seq=turn.seq, kind=kind, text=text, **fields)

    def _preview(self, turn, text):
        # An optional local presentation hook. Never await a driver or let
        # an overlay failure interfere with cancellation or a hold.
        try:
            if text is None and turn.hint_task and turn.hint_task is not asyncio.current_task():
                turn.hint_task.cancel()
            callback = getattr(self.router, "preview", None)
            if callback is not None:
                callback(turn.ticket, text)
        except Exception:
            return

    async def partial(self, text):
        turn = self.current
        if turn and turn.phase == "recording" and not turn.invalid:
            numbers = self.numbers(text)
            if numbers:
                turn.partial_numbers = numbers
            self._preview(turn, text if len(text) <= 4000 else None)
            await self.emit(turn, "partial", text[:4000])

    @staticmethod
    def numbers(text):
        return tuple(re.findall(r"\d+(?:\.\d+)?|[零一二三四五六七八九十百千万亿两]{2,}", text))

    def abort(self):
        turn = self.current
        if not turn:
            return
        if self.s.transcription is asyncio.current_task() and getattr(turn.ticket, "consumed", False):
            return  # this utterance itself requested a stop; publish its final
        self._preview(turn, None)
        self.current = None
        self.router.abort(turn.ticket)
        if turn.live_agent is not None and callable(getattr(turn.live_agent, "end_turn", None)):
            turn.live_agent.end_turn(True)
        self.s.drop_audio()
        self.s.audio_overflow = False
        task = self.s.transcription
        if task and task is not asyncio.current_task() and not task.done():
            task.cancel()

    async def finish(self, turn, pcm, early):
        text = ""
        try:
            transcript = await early.take() if early is not None else None
            if turn.live_agent is not None:
                transcript = await self.live_source.transcribe_local(pcm)
                if (not self.live_ready() or self.s.live is not turn.live_agent
                        or turn.live_identity != self.live_source.identity()):
                    raise ValueError("Live input changed")
            elif transcript is None:
                transcript = await self.s.transcribe(pcm) if heard_speech(pcm, 24000) else ""
            if self.current is not turn:
                return
            self.s._ptt_partial_epoch += 1
            text = clean_transcript(transcript)
            if self.s.guard_tripped() or len(text) > 4000:
                raise ValueError("voice input unavailable")
            if turn.partial_numbers and self.numbers(text) != turn.partial_numbers:
                # Number correction is a reviewable draft. A partial hypothesis
                # must not become a first write followed by another value.
                turn.ticket.request["number_conflict"] = True
            turn.phase = "submitting"
            outcome = await self.router.final(turn.ticket, text)
            if self.current is turn:
                await self.emit(turn, "final", text, outcome=outcome)
        except asyncio.CancelledError:
            if early is not None:
                early.cancel()
            raise
        except Exception:
            if self.current is turn:
                self.router.abort(turn.ticket)
                await self.emit(turn, "error", text[:4000], outcome="rejected", error="voice command not confirmed")
        finally:
            if self.current is turn:
                if turn.live_agent is not None and callable(getattr(turn.live_agent, "end_turn", None)):
                    turn.live_agent.end_turn(False)
                self.current = None
                self.s.drop_audio()
