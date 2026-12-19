"""R1 injection points: Session's table subscriber and Hub's session_factory.

The brain offers the hooks; this file proves they are wired through a real
websocket session and that a table reaching the brain announces exactly once.
"""

import asyncio

from freefall.config import Config
from freefall.server import Hub
from freefall.server.session import Session

from test_server import send, until
from ws_test_server import socket_dir, ws_connection

TABLE = dict(
    table="t1",
    frame_seq=3,
    frame=[128, 96],
    elements=[dict(n=1, role="AXButton", title="Save", id="save", x=10, y=10, w=40, h=20)],
)


class _Recorder:
    def __init__(self):
        self.tables = []

    def on_table(self, table):
        self.tables.append(table)


async def run():
    rec = _Recorder()
    hub = Hub(
        Config(provider="fake", decider="fake", stt="fake:search"),
        session_factory=lambda cfg, ws, task_ids=None: Session(
            cfg, ws, task_ids=task_ids, table_subscriber=rec
        ),
    )
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await send(
                ws,
                "session.create",
                mode="dry-run",
                modes=["dry-run", "background", "drive"],
                target_app="FixtureApp",
            )
            await until(ws, "session.created", brain="freefall/0.2")
            s = next(iter(hub.sessions))
            assert s.table_subscriber is rec

            await send(ws, "ax.elements", **TABLE)
            await asyncio.sleep(0.05)
            assert len(rec.tables) == 1 and rec.tables[0].table == "t1"

            await send(ws, "ax.elements", unchanged=True, table="t1", frame_seq=4, frame=[128, 96])
            await asyncio.sleep(0.05)
            assert len(rec.tables) == 2
            assert rec.tables[-1].frame_seq == 4


def test_session_factory_and_table_subscriber_over_a_websocket():
    asyncio.run(run())
