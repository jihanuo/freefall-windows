"""Public runtime hook: owner-only, post-create, cancellable, and closed on disconnect."""

import asyncio

from freefall.config import Config
from freefall.server import Hub

from test_server import send, until
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection


class Hook:
    def __init__(self):
        self.ready = []
        self.closed = []
        self.ready_event = asyncio.Event()

    async def session_ready(self, session, *, host=None, port=None):
        self.ready.append((session.id, host, port, session.owner))
        self.ready_event.set()

    async def session_closed(self, session):
        self.closed.append(session.id)


async def owner_flow():
    hook = Hook()
    hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"), owner_token=APP_OWNER_TOKEN, session_hook=hook, host="127.0.0.1", port=8765)
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(ws, "session.create", mode="dry-run", modes=["dry-run"], **owner_fields())
            created = await until(ws, "session.created")
            await asyncio.wait_for(hook.ready_event.wait(), 1)
            sid = created["session"]
            assert hook.ready == [(sid, "127.0.0.1", 8765, True)]
            assert hook.closed == []
        for _ in range(100):
            if hook.closed:
                break
            await asyncio.sleep(0.01)
    assert hook.closed == [sid]


def test_owner_session_runs_the_runtime_hook_after_create():
    asyncio.run(owner_flow())


async def non_owner_flow():
    hook = Hook()
    # No owner token on the brain: a plain local client is allowed, but the
    # product runtime must never start for it.
    hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"), session_hook=hook)
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(ws, "session.create", mode="dry-run", modes=["dry-run"])
            await until(ws, "session.created")
            await asyncio.sleep(0.05)
            assert hook.ready == [] and hook.closed == []
    assert hook.ready == [] and hook.closed == []


def test_non_owner_session_never_starts_the_runtime():
    asyncio.run(non_owner_flow())


async def hook_failure_does_not_break_the_session():
    class Bad(Hook):
        async def session_ready(self, session, *, host=None, port=None):
            raise RuntimeError("boom")

    hook = Bad()
    hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"), owner_token=APP_OWNER_TOKEN, session_hook=hook)
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(ws, "session.create", mode="dry-run", modes=["dry-run"], **owner_fields())
            await until(ws, "session.created")
            # The session keeps answering after the hook failed.
            await send(ws, "input.text.append", text="hello")
            await until(ws, "computer.label.updated")
        await asyncio.sleep(0.05)


def test_hook_failure_is_isolated_from_the_session():
    asyncio.run(hook_failure_does_not_break_the_session())
