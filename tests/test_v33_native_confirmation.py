"""One explicit human decision authorizes at most one native action."""
import asyncio
from types import SimpleNamespace

import pytest

from freefall.commands import parse_line
from freefall.server.dispatch import WireGate, WireSink


class Client:
    local = False
    mode = "background"
    target_app = "Fixture"
    cmd_id = "c_000000000001"

    def __init__(self):
        self.clock = SimpleNamespace(now=lambda: 1.0)
        self.frame = SimpleNamespace(seq=1, t=1.0, meta={})
        self.ring = SimpleNamespace(newest=lambda: self.frame)
        self.acted, self.action_times, self.posted = [], [], []
        self.reply = True
        self.after_label = None

    async def label(self, label):
        if self.after_label:
            self.after_label()

    def validate_mode(self, mode):
        assert mode == "background"

    def frame_hold(self, frame):
        return None

    async def request(self, key, kind, timeout, **data):
        if kind == "confirm.request":
            self.decision_id = data["cmd_id"]
            return self.reply
        assert kind == "computer.commands"
        self.posted.extend(data["cmds"])
        return {"ok": True}


@pytest.mark.parametrize(
    "scenario",
    ("allow", "reject", "forged", "changed_action", "changed_id", "changed_target", "changed_task", "changed_scope"),
)
def test_native_confirmation_is_scoped_and_consumed(scenario):
    async def run():
        client = Client()
        gate = WireGate.__new__(WireGate)
        gate.s, gate.held = client, set()
        sink = WireSink(client)
        cmd = parse_line("press return")
        if scenario != "forged":
            client.reply = scenario != "reject"
            decision = await gate.ask(cmd, SimpleNamespace(force=True, reason="fixture"))
            assert decision is client.reply
        if scenario == "changed_action":
            cmd = parse_line("press space")
        if scenario == "changed_id":
            client.cmd_id = "c_000000000002"
        if scenario == "changed_target":
            client.after_label = lambda: setattr(client, "target_app", "Different")
        if scenario == "changed_task":
            client.current = 77
        if scenario == "changed_scope":
            client.capture_mode = "screen"
        cmd.args["confirmed"] = True
        result = await sink.execute(cmd, client.frame)
        if scenario == "allow":
            assert result.error is None
            assert client.posted[0]["cmd_id"] == client.decision_id
            assert client.posted[0]["confirmed"] is True
            repeated = await sink.execute(cmd, client.frame)
            assert repeated.error == "missing_or_stale_user_confirmation"
            assert len(client.posted) == 1
        else:
            assert result.error == "missing_or_stale_user_confirmation"
            assert client.posted == []
    asyncio.run(run())
