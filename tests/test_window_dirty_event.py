"""Protocol window.dirty event validation and hook dispatch (no real OS input)."""

from __future__ import annotations

import asyncio
import json

import pytest

from freefall.config import Config
from freefall.server.session import Session


def test_window_dirty_event_calls_hook_and_validates_pid():
    async def go():
        session = Session(Config(provider="fake", decider="fake", stt="off"))
        seen: list[int] = []
        session.window_dirty_hook = seen.append
        await session.receive(json.dumps({"type": "window.dirty", "data": {"pid": 4242}}))
        assert seen == [4242]
        for bad in (0, -1, "4242", True, 0x1_0000_0000, None):
            with pytest.raises(ValueError, match="window dirty pid"):
                await session.receive(json.dumps({"type": "window.dirty", "data": {"pid": bad}}))
        assert seen == [4242]

    asyncio.run(go())


def test_window_dirty_event_awaits_async_hook():
    async def go():
        session = Session(Config(provider="fake", decider="fake", stt="off"))
        seen: list[int] = []

        async def hook(pid: int) -> None:
            await asyncio.sleep(0)
            seen.append(pid)

        session.window_dirty_hook = hook
        await session.receive(json.dumps({"type": "window.dirty", "data": {"pid": 77}}))
        assert seen == [77]

    asyncio.run(go())
