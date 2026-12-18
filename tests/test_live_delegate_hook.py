"""F4: the delegate hook. Without an injected delegate nothing changes (the
native planner, `stop` and `status` as before); with one, only submit,
status, cancel and the one completion note go through it."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from freefall.clock import SessionClock
from freefall.live.agent import Delegate, LiveAgent, NativeDelegate
from freefall.live.fake import FakeLiveBackend


class NoteBackend(FakeLiveBackend):
    """Records the notes the agent sends to the model."""

    def __init__(self):
        super().__init__()
        self.notes: list[str] = []

    async def send_text(self, text: str) -> None:
        self.notes.append(text)


def session():
    return SimpleNamespace(
        clock=SessionClock(),
        emit=AsyncMock(),
        emit_media=AsyncMock(),
        live=None,
        job=None,
    )


class FakeDelegate:
    def __init__(self):
        self.calls = []
        self.done = asyncio.Event()
        self.state = "running"

    async def submit(self, text):
        self.calls.append(("submit", text))
        return {"task_id": "ext_1", "state": "running"}

    async def status(self):
        self.calls.append(("status",))
        return [{"id": "ext_1", "state": self.state}]

    async def cancel(self):
        self.calls.append(("cancel",))

    async def wait(self, task_id):
        self.calls.append(("wait", task_id))
        await self.done.wait()
        return {"state": "done", "notes": ["wrote 3 records"]}


def test_an_injected_delegate_takes_delegate_status_stop_and_one_note():
    async def run():
        s = session()
        backend = NoteBackend()
        fake = FakeDelegate()
        agent = LiveAgent(s, backend, None, None, delegate=fake)
        result = await agent.tool_task("delegate", text="write 10 records")
        assert result["ok"] and result["task_id"] == "ext_1" and result["state"] == "running"
        # submit returned at once; the note waits for the delegate.
        assert backend.notes == []
        status = await agent.tool_task("status")
        assert status == {"ok": True, "tasks": [{"id": "ext_1", "state": "running"}]}
        fake.done.set()
        await asyncio.sleep(0.05)
        # One completion, one note.
        sent = [n for n in backend.notes if "ext_1" in n]
        assert sent == ["[Freefall note] Delegated task #ext_1 ended (done): wrote 3 records"]
        assert fake.calls == [("submit", "write 10 records"), ("status",), ("wait", "ext_1")]
        # The same waiter never sends a second note.
        fake.done.set()
        await asyncio.sleep(0.02)
        assert [n for n in backend.notes if "ext_1" in n] == sent
        await agent.tool_task("stop")
        assert fake.calls[-1] == ("cancel",)
        return agent

    asyncio.run(run())


def test_without_a_delegate_the_native_planner_is_used_and_unchanged():
    async def run():
        s = session()
        task = SimpleNamespace(id=7)
        s.start = AsyncMock(return_value={"task_id": 7, "state": "running"})
        s.stop = AsyncMock()
        s.describe = lambda t: {"id": t.id, "state": "done", "notes": ["ok"]} if t else {}
        s.tasks = SimpleNamespace(get=lambda i: task if i == 7 else None, recent=lambda n: [task])
        agent = LiveAgent(s, NoteBackend(), None, None)
        assert isinstance(agent.delegate, NativeDelegate) and agent.delegate.s is s
        result = await agent.tool_task("delegate", text="open the file")
        assert result == {
            "ok": True,
            "task_id": 7,
            "state": "running",
            "note": "the planner is working; you will get a note when it ends",
        }
        # The live model's text is never a user task for memory.
        s.start.assert_awaited_once_with("open the file", user=False)
        status = await agent.tool_task("status")
        assert status == {"ok": True, "tasks": [{"id": 7, "state": "done", "notes": ["ok"]}]}
        await agent.tool_task("stop")
        s.stop.assert_awaited_once()
        # The watcher read the native job, once, and sent one note.
        await asyncio.sleep(0.02)
        assert [n for n in agent.backend.notes if "#7" in n] == [
            "[Freefall note] Delegated task #7 ended (done): ok"
        ]

    asyncio.run(run())


def test_delegate_errors_are_reported_not_raised():
    class Refusing:
        async def submit(self, text):
            raise ValueError("busy: another action is running")

        async def status(self):
            return []

        async def cancel(self):
            pass

        async def wait(self, task_id):
            return {}

    async def run():
        agent = LiveAgent(session(), FakeLiveBackend(), None, None, delegate=Refusing())
        result = await agent.tool_task("delegate", text="x")
        assert result == {"ok": False, "error": "busy: another action is running"}
        assert await agent.tool_task("delegate", text="   ") == {"ok": False, "error": "delegate needs text"}

    asyncio.run(run())


def test_the_hook_needs_nothing_beyond_the_session():
    # The protocol is structural: the native delegate satisfies it, and no
    # external runtime (OpenCode or otherwise) is imported for the default.
    assert isinstance(NativeDelegate(None), Delegate)
    assert not isinstance(object(), Delegate)
