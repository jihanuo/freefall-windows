"""No network, model or real audio. Production WebSocket receive entry."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.server.session import Session


def receive(session, event, data):
    return asyncio.run(Session.receive(session, json.dumps({"type":event, "data":data})))


@pytest.mark.parametrize("change", [
    {"command_id": ""}, {"command_id": "x"*97}, {"text": " "}, {"text": "a"*4001},
    {"mode": "drive"}, {"scope": "other"}, {"replay": 1}, {"origin": "user"},
    {"spoken": True}, {"routine_only": True}, {"token": "untrusted"},
])
def test_bad_envelope_cannot_reach_planner(change):
    session = SimpleNamespace(task_submitter=AsyncMock(), mode="dry-run", target_app=None)
    data = {"text":"修改另一份合同", "mode":"dry-run", "scope":"", "replay":False,"command_id":"c1"}
    with pytest.raises(ValueError):
        receive(session,"input.task.enqueue",data | change)
    session.task_submitter.assert_not_awaited()


@pytest.mark.parametrize("replay",[False,True])
def test_explicit_envelope_never_reclassifies_or_upgrades_a_replay(replay):
    session = SimpleNamespace(task_submitter=AsyncMock(), mode="dry-run", target_app=None,validate_mode=Mock())
    data = {"text":"帮我整理进度表？","mode":"dry-run","scope":"","replay":replay,"command_id":"c1"}
    receive(session,"input.task.enqueue",data)
    session.task_submitter.assert_awaited_once_with(session,data["text"],mode="dry-run",scope="",
                                                    intent="enqueue",command_id="c1",user=not replay)


def test_interrupted_ptt_drops_audio_and_does_not_transcribe():
    early=Mock()
    session=SimpleNamespace(audio=bytearray(b"pcm"),early=early,_ptt_partial_epoch=4,
                            _ptt_partial_text="partial",audio_overflow=True,listen=AsyncMock())
    session.drop_audio=lambda:Session.drop_audio(session)
    receive(session,"input.audio.cancel",{})
    receive(session,"input.audio.cancel",{})
    assert not session.audio and not session.audio_overflow and not session._ptt_partial_text
    early.cancel.assert_called_once()
    session.listen.assert_not_awaited()
