"""An interrupted reply's voice is not played (F1).

The client drops what it had queued when `live.activity interrupted` arrives,
and drops audio stamped before that event. These tests pin the brain's half
of the contract: the marker goes out, and audio riding on the interrupted
message is not sent on as if it were a new reply.
"""

import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

from freefall.clock import SessionClock
from freefall.live import LiveEvent
from freefall.live.agent import LiveAgent
from freefall.live.fake import FakeLiveBackend
from freefall.live.gemini import GeminiLiveBackend

AUDIO = base64.b64encode(b"\x01\x02" * 240).decode()


class StubGeminiSession:
    def __init__(self, msgs):
        self.msgs = list(msgs)

    async def recv_message(self):
        if not self.msgs:
            from freefall.providers.base import ProviderError

            raise ProviderError("closed")
        return self.msgs.pop(0)


def test_audio_riding_on_the_interrupted_message_is_dropped():
    b = GeminiLiveBackend(api_key="k")
    b.session = StubGeminiSession(
        [
            {"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": AUDIO}}]}}},
            {
                "serverContent": {
                    "interrupted": True,
                    "modelTurn": {"parts": [{"inlineData": {"data": AUDIO}}, {"text": "tail"}]},
                }
            },
            {"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": AUDIO}}]}}},
        ]
    )

    async def run():
        return [e.kind async for e in b.events()]

    kinds = asyncio.run(run())
    # Before the interruption, the marker with no audio or text of its own,
    # then the next reply's audio.
    assert kinds == ["audio_out", "interrupted", "audio_out", "error", "closed"]


def test_the_agent_marks_the_interruption_between_the_old_and_new_voice():
    order: list[str] = []

    async def emit(kind, **data):
        order.append(f"event:{kind}" + (":interrupted" if data.get("interrupted") else ""))

    async def emit_media(kind, payload):
        order.append(f"media:{kind}")

    s = SimpleNamespace(
        clock=SessionClock(),
        emit=AsyncMock(side_effect=emit),
        emit_media=AsyncMock(side_effect=emit_media),
        live=None,
    )
    backend = FakeLiveBackend()
    agent = LiveAgent(s, backend, None, None, speak=True)

    async def run():
        await agent._on_event(LiveEvent("audio_out", audio=b"\0\0" * 240))
        await agent._on_event(LiveEvent("interrupted"))
        await agent._on_event(LiveEvent("audio_out", audio=b"\0\0" * 240))
        await agent._on_event(LiveEvent("turn_complete"))

    asyncio.run(run())
    # The client flushes on the marker and drops anything stamped before it;
    # the audio after the marker is the next reply and goes to the speaker.
    assert order == ["media:3", "event:live.activity:interrupted", "media:3"]
    assert agent.metrics.interrupts == 1
