"""MCP strict mode: a call reaches the app's session in the brain, or fails.

In default mode a brain that cannot answer (none is running, its endpoint is
stale, its token is refused) means a local dry-run session. The MCP client
then observes another capture and has its input simulated, while it believes
it works on the app's session. With FREEFALL_MCP_STRICT=1 (or
Bridge(strict=True)) the call fails with BindingError instead, and no local
session starts, whatever is wrong: a missing, malformed or stale endpoint, a
wrong token, a brain without an app, or a listener that is not the expected
brain (another program on the port, or another app session than the one the
caller expects). Default mode keeps its fallback.

Offline: the real Bridge and the real Hub.control over an in-memory pipe, on
either OS's control channel. Only the connect call is replaced, and a local
Session is a stand-in that fails the test when a strict bridge builds one.
No socket, app, model, capture or input.
"""

from __future__ import annotations

import asyncio
import json
from base64 import b64encode
from io import BytesIO
from types import SimpleNamespace

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image

import freefall.mcp as mcp
from freefall.config import Config
from freefall.mcp import BindingError, Bridge, build
from freefall.server import Hub

TOKEN = "a" * 64  # the per-run token a brain writes to its endpoint file
OLD_TOKEN = "b" * 64  # what an earlier run left there
PORT = 43123


class LocalSession:
    """Stands in for the local dry-run session a default-mode bridge starts."""

    built: list = []
    forbidden = False  # a strict test: building one is the bug this module is about

    def __init__(self, cfg):
        if LocalSession.forbidden:
            raise AssertionError("strict mode started a local session")
        LocalSession.built.append(self)

    async def call(self, op, **args):
        return {"local": True, "op": op}

    async def close(self):
        pass


@pytest.fixture(autouse=True)
def local_sessions(monkeypatch):
    """Every local session the bridges of this test started, in order."""
    LocalSession.built, LocalSession.forbidden = [], False
    monkeypatch.setattr(mcp, "Session", LocalSession)
    monkeypatch.setattr(mcp, "load_config", lambda: Config())
    return LocalSession.built


def strict_bridge(**kwargs):
    """A strict bridge; a local session built in this test from now on fails it."""
    LocalSession.forbidden = True
    return Bridge(strict=True, **kwargs)


async def refused(bridge, op, match, **args):
    """`op` on a strict bridge raises BindingError that says `match`."""
    with pytest.raises(BindingError, match=match):
        await bridge.call(op, **args)
    assert bridge.local is None


class AppSession:
    """The app's session in a brain: answers control ops like Session.call, without a screen."""

    def __init__(self, session_id):
        self.id = session_id
        self.calls = []
        buf = BytesIO()
        Image.new("RGB", (8, 6), "white").save(buf, "JPEG")
        self.jpeg = b64encode(buf.getvalue()).decode()

    async def call(self, op, **args):
        self.calls.append((op, args))
        if op == "observe":
            return {"jpeg": self.jpeg, "seq": 1, "label": "Listening", "mode": "dry-run", "tasks": []}
        if op == "tasks":
            return []
        raise ValueError("unknown operation")


class Wire:
    """One direction of an in-memory connection: what one side write()s, the other readline()s."""

    def __init__(self):
        self.incoming = asyncio.StreamReader(limit=16 << 20)

    def write(self, data):
        self.incoming.feed_data(data)

    async def drain(self):
        pass

    def close(self):
        if not self.incoming.at_eof():
            self.incoming.feed_eof()


class Reset:
    """The write side of a connection the peer reset: the first drain fails."""

    def write(self, data):
        pass

    async def drain(self):
        raise ConnectionResetError(104, "Connection reset by peer")

    def close(self):
        pass


class Brain:
    """A brain process at the end of the channel: its Hub answers, with `token` on Windows."""

    def __init__(self, *sessions, token):
        self.hub = Hub(Config())
        self.hub.sessions.update(sessions)
        self.token = token
        self.served = []

    def connect(self):
        """(reader, writer) for the bridge; the brain serves the other end."""
        to_brain, to_bridge = Wire(), Wire()
        self.served.append(asyncio.create_task(self.hub.control(to_brain.incoming, to_bridge, token=self.token)))
        return to_bridge.incoming, to_brain


class OtherProgram:
    """Another program on the port: it sends `line` (or nothing) and closes, or resets the connection."""

    def __init__(self, line=None, reset=False):
        self.line = line
        self.reset = reset

    def connect(self):
        if self.reset:
            return asyncio.StreamReader(limit=16 << 20), Reset()
        answers = Wire()
        if self.line is not None:
            answers.write(self.line)
        answers.close()
        return answers.incoming, Wire()


class Channel:
    """The brain's control channel of one OS, with its connect call replaced."""

    def __init__(self, windows, path):
        self.windows = windows
        self.path = path
        self.listener = None  # nothing listens, as after the brain that wrote the endpoint exited
        self.connects = []  # every address a bridge tried to connect to

    def endpoint(self, *, token=TOKEN, port=PORT):
        """Write a well-formed endpoint file. Only Windows has one."""
        if self.windows:
            self.write_endpoint(json.dumps({"port": port, "token": token}))

    def write_endpoint(self, text):
        """Write `text` as the endpoint file."""
        self.path.write_text(text, encoding="utf-8")

    def brain(self, *sessions, token=TOKEN):
        """A brain listening at the end of the channel. POSIX has no token, so it ignores `token`."""
        self.listener = Brain(*sessions, token=token if self.windows else None)
        return self.listener

    async def open(self, *address, limit):
        self.connects.append(address)
        if self.listener is None:
            raise ConnectionRefusedError(111, "Connection refused")
        return self.listener.connect()


def channel_for(monkeypatch, tmp_path, platform):
    """Wire one OS's control channel to an in-memory Channel: the endpoint file
    is real, and so is the Bridge code that reads it."""
    windows = platform == "win32"
    channel = Channel(windows, tmp_path / ("control-8765.json" if windows else "control-8765.sock"))
    monkeypatch.setattr(mcp, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(mcp, "socket_path", lambda port: channel.path)
    monkeypatch.setenv("FREEFALL_PORT", "8765")
    monkeypatch.delenv(mcp.STRICT_ENV, raising=False)
    if windows:
        monkeypatch.setattr(asyncio, "open_connection", channel.open)
    else:
        monkeypatch.setattr(asyncio, "open_unix_connection", channel.open, raising=False)
    return channel


@pytest.fixture(params=["win32", "darwin"])
def channel(request, monkeypatch, tmp_path):
    """Either OS's control channel, whatever this computer runs."""
    return channel_for(monkeypatch, tmp_path, request.param)


def text_of(result) -> str:
    return " ".join(part.text for part in result.content if getattr(part, "text", None))


# ------------------------------------------------ bound: the app's session answers


@pytest.mark.parametrize("expected", [None, "s_app"])
def test_a_correct_endpoint_observes_the_apps_session(channel, local_sessions, expected):
    app = AppSession("s_app")
    brain = channel.brain(app)
    channel.endpoint()

    async def run():
        bridge = strict_bridge(expected_session=expected)
        assert (await bridge.call("observe"))["label"] == "Listening"
        assert await bridge.call("tasks") == []
        await bridge.close()
        for served in brain.served:
            await served

    asyncio.run(run())
    assert app.calls == [("observe", {}), ("tasks", {})]  # the token reached the brain, not the op
    if channel.windows:  # the port is the one the endpoint file names
        assert channel.connects == [("127.0.0.1", PORT)] * 2
    else:
        assert channel.connects == [(channel.path,)] * 2
    assert local_sessions == []  # the app's session answered, so nothing local started


def test_a_control_answer_names_the_app_session_that_gave_it():
    async def run():
        brain = Brain(AppSession("s_app"), token=TOKEN)
        reader, writer = brain.connect()
        writer.write(json.dumps({"op": "tasks", "token": TOKEN}).encode() + b"\n")
        await writer.drain()
        answer = json.loads(await reader.readline())
        await brain.served[0]
        return answer

    assert asyncio.run(run()) == {"value": [], "session": "s_app"}


def test_a_strict_mcp_server_observes_through_the_app(channel, local_sessions):
    channel.brain(AppSession("s_app"))
    channel.endpoint()

    async def run():
        async with create_connected_server_and_client_session(build(strict_bridge())) as c:
            return await c.call_tool("freefall_observe", {})

    result = asyncio.run(run())
    assert not result.isError
    assert json.loads(result.content[0].text)["label"] == "Listening"
    assert result.content[1].mimeType == "image/jpeg"
    assert local_sessions == []


# ------------------------------------------------ refused: nothing local answers instead


@pytest.mark.parametrize(
    "text, match",
    [
        (None, "no brain endpoint"),  # no file: no brain is running
        ("", "not a brain endpoint"),
        (json.dumps([]), "not a brain endpoint"),
        (json.dumps({"port": PORT}), "not a brain endpoint"),  # no token
        (json.dumps({"port": "x", "token": TOKEN}), "not a brain endpoint"),
        (json.dumps({"port": PORT + 65536, "token": TOKEN}), "not a brain endpoint"),
        (json.dumps({"port": PORT, "token": 5}), "not a brain endpoint"),
        (json.dumps({"port": PORT, "token": ""}), "not a brain endpoint"),
    ],
    ids=[
        "missing",
        "empty",
        "list",
        "no-token",
        "port-not-a-number",
        "port-out-of-range",
        "token-not-text",
        "no-token-text",
    ],
)
def test_a_missing_or_malformed_endpoint_is_refused(monkeypatch, tmp_path, local_sessions, text, match):
    channel = channel_for(monkeypatch, tmp_path, "win32")
    app = AppSession("s_app")
    channel.brain(app)  # a brain may well be running: the endpoint does not say so
    if text is not None:
        channel.write_endpoint(text)

    async def run():
        await refused(strict_bridge(), "observe", match)

    asyncio.run(run())
    assert channel.connects == [] and app.calls == []  # nothing was connected to or asked
    assert local_sessions == []


def test_a_stale_endpoint_is_an_error_not_a_fallback(channel, local_sessions):
    """The brain that wrote the endpoint exited, and nothing listens there any more."""
    channel.endpoint()
    channel.listener = None

    async def run():
        await refused(strict_bridge(), "observe", r"nothing (answers|listens) at control-8765")

    asyncio.run(run())
    assert local_sessions == []


def test_a_refused_token_is_an_error_not_a_fallback(monkeypatch, tmp_path, local_sessions):
    """The endpoint file is from an earlier run; the brain that runs now has another token."""
    channel = channel_for(monkeypatch, tmp_path, "win32")
    app = AppSession("s_app")
    brain = channel.brain(app)
    channel.endpoint(token=OLD_TOKEN)

    async def run():
        bridge = strict_bridge()
        await refused(bridge, "observe", "refused its token")
        channel.endpoint()  # the app wrote a fresh endpoint
        assert (await bridge.call("observe"))["label"] == "Listening"  # the same bridge binds then
        await bridge.close()
        for served in brain.served:
            await served

    asyncio.run(run())
    assert app.calls == [("observe", {})] and local_sessions == []  # the refused call never reached the app


def test_another_app_session_than_the_expected_one_is_refused(channel, local_sessions):
    """The brain answers, but for another app session than the one the caller expects."""
    app = AppSession("s_other")
    channel.brain(app)
    channel.endpoint()

    async def run():
        await refused(strict_bridge(expected_session="s_expected"), "observe", "another app session, not s_expected")

    asyncio.run(run())
    assert local_sessions == []


@pytest.mark.parametrize(
    "other",
    [
        OtherProgram(),  # closes without an answer
        OtherProgram(reset=True),
        OtherProgram(b"HTTP/1.1 400 Bad Request\r\n\r\n"),
        OtherProgram(b'{"status": "ok"}\n'),  # JSON, but not a brain's answer
        OtherProgram(b'{"value": {"label": "Working"}}\n'),  # a value, but no app session named
        OtherProgram(b'{"value": {}, "session": 5}\n'),
        OtherProgram(b"[]\n"),
        OtherProgram(b"\xff\xfe\n"),
    ],
    ids=["closed", "reset", "http", "no-value", "no-session", "bad-session", "list", "not-utf8"],
)
def test_another_program_on_the_port_is_refused(channel, local_sessions, other):
    """A stale endpoint's port was taken by a program that is not a brain."""
    channel.endpoint()
    channel.listener = other

    async def run():
        await refused(strict_bridge(), "observe", "Strict mode")

    asyncio.run(run())
    assert local_sessions == []


def test_a_brain_without_an_app_is_an_error_not_a_fallback(channel, local_sessions):
    channel.brain()  # running, but no app session is connected
    channel.endpoint()

    async def run():
        await refused(strict_bridge(), "observe", "no app is connected")

    asyncio.run(run())
    assert local_sessions == []


def test_a_listener_that_imitates_the_answer_needs_an_expected_session(channel, local_sessions):
    """The limit of strict mode: the endpoint and the answer are all a listener
    can be known by, so one that holds the endpoint and names a session is not
    told from a brain. A caller that names the session it expects is answered
    by that session or nobody."""
    channel.endpoint()
    channel.listener = OtherProgram(b'{"value": [], "session": "s_other"}\n')

    async def run():
        assert await strict_bridge().call("tasks") == []
        await refused(strict_bridge(expected_session="s_expected"), "tasks", "another app session, not s_expected")

    asyncio.run(run())
    assert local_sessions == []


def test_a_strict_tool_call_is_an_error_saying_what_is_wrong(channel, local_sessions):
    """The MCP client gets one tool result with the reason: never a stack, and never a local session's screen."""
    channel.endpoint()
    channel.listener = None

    async def run():
        async with create_connected_server_and_client_session(build(strict_bridge())) as c:
            return await c.call_tool("freefall_observe", {})

    result = asyncio.run(run())
    text = text_of(result)
    assert result.isError and "Strict mode: nothing" in text and "control-8765" in text
    assert "Traceback" not in text and 'File "' not in text
    assert local_sessions == []


# ------------------------------------------------ default mode: the fallback as it was


@pytest.mark.parametrize("start", [lambda c: None, lambda c: c.brain()], ids=["stale", "offline"])
def test_default_mode_still_falls_back_to_a_local_session(channel, local_sessions, start):
    channel.endpoint()
    listener = start(channel)

    async def run():
        bridge = Bridge()
        assert await bridge.call("tasks") == {"local": True, "op": "tasks"}
        local = bridge.local
        if listener is not None:
            for served in listener.served:
                await served
        await bridge.close()
        return local

    local = asyncio.run(run())
    assert local is not None and local_sessions == [local]  # one local session answered


def test_default_mode_still_falls_back_after_a_refused_token(monkeypatch, tmp_path, local_sessions):
    channel = channel_for(monkeypatch, tmp_path, "win32")
    channel.brain(AppSession("s_app"))
    channel.endpoint(token=OLD_TOKEN)

    async def run():
        return await Bridge().call("tasks")

    assert asyncio.run(run()) == {"local": True, "op": "tasks"}
    assert len(local_sessions) == 1


# ------------------------------------------------ the switch: build() and run()


def test_build_reads_strict_mode_from_the_environment(monkeypatch):
    made = []

    class Recording(Bridge):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(mcp, "Bridge", Recording)
    monkeypatch.delenv(mcp.STRICT_ENV, raising=False)
    build()
    assert made[-1].strict is False  # the CLI as it was: a local session when no brain answers
    for on in ("1", "true", "yes", "on"):
        monkeypatch.setenv(mcp.STRICT_ENV, on)
        build()
        assert made[-1].strict is True, on
    monkeypatch.setenv(mcp.STRICT_ENV, "1")
    build(strict=False)
    assert made[-1].strict is False  # what the caller passes wins over the environment
    monkeypatch.setenv(mcp.STRICT_ENV, "maybe")
    with pytest.raises(ValueError, match="FREEFALL_MCP_STRICT must be 1 or 0, not 'maybe'"):
        build()  # a value nobody understands never means the default mode
    monkeypatch.delenv(mcp.STRICT_ENV)
    build(expected_session="s_app")
    assert made[-1].strict is True and made[-1].expected_session == "s_app"  # an expected session implies strict
    with pytest.raises(TypeError):
        Bridge(expected_session=5)


def test_run_passes_strict_mode_to_the_stdio_and_the_http_server(monkeypatch):
    monkeypatch.setenv(mcp.STRICT_ENV, "1")
    bridges = []

    class Recording(Bridge):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            bridges.append(self)

    monkeypatch.setattr(mcp, "Bridge", Recording)
    ran = []
    monkeypatch.setattr(mcp.FastMCP, "run", lambda self: ran.append("stdio"))
    mcp.run(None)

    class HttpServer:
        async def run_streamable_http_async(self):
            ran.append("http")

    built = []

    def http_build(bridge=None, host=None, port=None, *, http=False):
        built.append((bridge, host, port, http))
        return HttpServer()

    monkeypatch.setattr(mcp, "build", http_build)
    mcp.run("127.0.0.1:8766")
    assert ran == ["stdio", "http"] and [b.strict for b in bridges] == [True, True]
    assert built == [(bridges[-1], "127.0.0.1", 8766, True)]
