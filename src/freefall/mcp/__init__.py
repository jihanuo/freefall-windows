"""Freefall MCP tools. The app is the only live input backend.

Every call goes to the brain over its control channel, where the app's session
answers. In default mode a brain that cannot answer (none is running, its
endpoint is stale or its token is refused) means a local dry-run session
instead, which captures the screen itself and simulates input. Strict mode
(FREEFALL_MCP_STRICT=1, or Bridge(strict=True)) never starts one: the call
fails with BindingError, which says what is wrong with the endpoint.
"""

import asyncio
import hmac
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings
from mcp.types import ImageContent, TextContent
from starlette.responses import Response
from pydantic import BaseModel, Field

from ..config import load_config
from ..server import Session, socket_path

Mode = Literal["dry-run", "background", "drive", "guide"]


class LocalHTTP(FastMCP):
    def streamable_http_app(self):
        token = os.environ.get("FREEFALL_MCP_TOKEN", "")
        if len(token) < 32 or not token.isascii() or not token.isprintable() or " " in token:
            raise ValueError("Set FREEFALL_MCP_TOKEN to a random token (32+ printable ASCII characters, no spaces)")
        expected = ("Bearer " + token).encode()
        app = super().streamable_http_app()

        def authenticate(next_app):
            async def handle(scope, receive, send):
                if scope["type"] == "http":
                    values = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
                    if len(values) != 1 or not hmac.compare_digest(values[0], expected):
                        return await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                            scope, receive, send
                        )
                await next_app(scope, receive, send)

            return handle

        app.add_middleware(authenticate)
        return app


class Decision(BaseModel):
    name: str
    kind: Literal["predicate", "choice", "score"]
    instructions: str
    options: list[str] | None = None
    levels: int | None = Field(None, ge=2, le=10)


STRICT_ENV = "FREEFALL_MCP_STRICT"

_NOT_A_BRAIN = "Strict mode: the endpoint did not answer like a brain: another program may have its port"


class BindingError(ConnectionError):
    """Strict mode: no app session of a brain answered the call, and nothing
    ran in its place. The message says what is wrong with the endpoint."""


class Bridge:
    """Calls the brain over its control channel, where the app's session answers.

    Strict mode binds every call to that session and never starts a local one:
    a missing, malformed or stale endpoint, a connection that closes before the
    answer, a refused token, a brain without an app and a listener that does
    not answer like a brain each raise BindingError.

    What a strict call verifies: the endpoint file the brain wrote under the
    user's profile, the port it names, the token it issued (the brain compares
    it in constant time) and an answer that names the app session. That is all
    the identity the control protocol has, so a listener holding that token
    which imitates such an answer passes. A caller that knows which app session
    it expects (the id from session.created) passes expected_session, and any
    other session is refused. An expected session implies strict mode.
    """

    def __init__(self, strict=False, expected_session=None):
        if expected_session is not None and not isinstance(expected_session, str):
            raise TypeError("expected_session must be the app's session id")
        self.expected_session = expected_session or None
        self.strict = bool(strict) or self.expected_session is not None
        self.local = None

    async def close(self):
        if self.local:
            await self.local.close()
            self.local = None

    @staticmethod
    def _endpoint(path):
        """The brain's (port, token) from its endpoint file. OSError when there
        is no such file; ValueError, KeyError or TypeError when it is not one."""
        endpoint = json.loads(Path(path).read_text(encoding="utf-8"))
        port, token = int(endpoint["port"]), endpoint["token"]
        if not isinstance(token, str) or not token or not 1 <= port <= 65535:
            raise ValueError("not a brain endpoint")
        return port, token

    @staticmethod
    async def _open_windows(path):
        """(reader, writer, token) for the brain's loopback control port, or
        None when no brain is running (missing, stale or malformed endpoint)."""
        try:
            port, token = Bridge._endpoint(path)
            async with asyncio.timeout(5):
                reader, writer = await asyncio.open_connection("127.0.0.1", port, limit=16 << 20)
        except (OSError, ValueError, KeyError, TypeError, TimeoutError):
            return None
        return reader, writer, token

    @staticmethod
    def _unbound(path):
        """BindingError saying why no brain answers at the endpoint file `path`."""
        name = Path(path).name
        try:
            Bridge._endpoint(path)
        except OSError:
            return BindingError(f"Strict mode: no brain endpoint at {name}: the app is not running")
        except (ValueError, KeyError, TypeError):
            return BindingError(f"Strict mode: {name} is not a brain endpoint")
        return BindingError(
            f"Strict mode: nothing answers at {name}: an earlier run left it behind, so start the app again"
        )

    async def _connect(self):
        """(reader, writer, token) for the brain's control endpoint, or None in
        default mode when no brain answers. Strict mode raises instead."""
        path = socket_path(int(os.getenv("FREEFALL_PORT", "8765")))
        if sys.platform == "win32":
            conn = await self._open_windows(path)
            if conn is None and self.strict:
                raise self._unbound(path)
            return conn
        try:
            reader, writer = await asyncio.open_unix_connection(path, limit=16 << 20)
            return reader, writer, None
        except (FileNotFoundError, ConnectionRefusedError):
            if self.strict:
                name = Path(path).name
                raise BindingError(
                    f"Strict mode: nothing listens at {name}: the app is not running, or an earlier run left it behind"
                ) from None
            return None

    def _bound(self, response):
        """Strict mode: the value of a brain's answer for the expected app
        session, else BindingError."""
        if not isinstance(response, dict):
            raise BindingError(_NOT_A_BRAIN)
        if response.get("error") == "unauthorized":
            raise BindingError(
                "Strict mode: the brain endpoint refused its token: an earlier run left it behind, "
                "or another program has its port"
            )
        if "error" in response:
            raise ValueError(response["error"])  # the brain's own refusal, as in default mode
        if "offline" in response:
            raise BindingError("Strict mode: the brain is running, but no app is connected to it")
        if "value" not in response:
            raise BindingError(_NOT_A_BRAIN)
        session = response.get("session")
        if not isinstance(session, str) or not session or not session.isascii():
            raise BindingError(
                "Strict mode: the endpoint answered without naming its app session: an earlier "
                "version of the brain, or another program. Start the app again"
            )
        if self.expected_session is not None:
            if not hmac.compare_digest(session.encode(), self.expected_session.encode()):
                raise BindingError(
                    f"Strict mode: the brain endpoint answered for another app session, not {self.expected_session}"
                )
        return response["value"]

    async def call(self, op, **args):
        conn = await self._connect()
        if conn is not None:
            reader, writer, token = conn
            request = dict(op=op, **args)
            if token is not None:
                request["token"] = token
            try:
                writer.write(json.dumps(request).encode() + b"\n")
                await writer.drain()
                response = json.loads(await reader.readline())
            except OSError:
                # Closed before the answer: a listener that is not a brain, or a brain that went away.
                if not self.strict:
                    raise
                raise BindingError(
                    "Strict mode: the endpoint closed the connection without an answer: "
                    "another program may have its port"
                ) from None
            except ValueError:
                # Not JSON (a closed connection reads as empty, and another program speaks its own protocol).
                if not self.strict:
                    raise
                raise BindingError(_NOT_A_BRAIN) from None
            finally:
                writer.close()
            if self.strict:
                value = self._bound(response)
                await self.close()
                return value
            if token is not None and response.get("error") == "unauthorized":
                response = {}  # endpoint file from an older run: use the local session
            if "error" in response:
                raise ValueError(response["error"])
            if "value" in response:
                await self.close()
                return response["value"]
        if not self.local:
            self.local = Session(load_config())
        return await self.local.call(op, **args)


def _strict(strict):
    """`strict` as the caller gave it, else what FREEFALL_MCP_STRICT says."""
    if strict is not None:
        return strict
    raw = os.environ.get(STRICT_ENV, "").strip().lower()
    if raw in ("", "0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    raise ValueError(f"{STRICT_ENV} must be 1 or 0, not {raw!r}")


def build(bridge=None, host="127.0.0.1", port=8766, *, http=False, strict=None, expected_session=None):
    """The MCP server. `strict` (None: FREEFALL_MCP_STRICT decides) and
    `expected_session` configure the bridge this makes itself; a bridge passed
    in is used as it is."""
    bridge = bridge or Bridge(strict=_strict(strict), expected_session=expected_session)

    @asynccontextmanager
    async def lifespan(server):
        try:
            yield {}
        finally:
            await bridge.close()

    # Resolve the SDK lifespan forward reference before settings validation.
    Settings.model_rebuild()
    server = LocalHTTP if http else FastMCP
    m = server(
        "freefall",
        host=host,
        port=port,
        stateless_http=http,
        lifespan=None if http else lifespan,
    )

    @m.tool()
    async def freefall_observe():
        """Return the latest JPEG, frame sequence, mode, label and task states."""
        data = await bridge.call("observe")
        jpeg = data.pop("jpeg")
        return [
            TextContent(type="text", text=json.dumps(data)),
            ImageContent(type="image", data=jpeg, mimeType="image/jpeg"),
        ]

    @m.tool()
    async def freefall_run_task(
        text: str,
        mode: Mode | None = None,
        provider: str | None = None,
        decider: str | None = None,
    ) -> dict:
        """Start a task in `mode`, or in the app's current mode (Background by default; dry-run
        without the app). Poll freefall_task_status with task_id. Drive needs explicit app consent."""
        return await bridge.call("run_task", text=text, mode=mode, provider=provider, decider=decider)

    @m.tool()
    async def freefall_task_status(id: int) -> dict:
        """Look up one task by the numeric task_id freefall_run_task returned, as `id`: its state,
        notes and outcome ("needs_input" when it ended on a question for the user,
        "completed", "stopped", or null while running). Treat the id as an opaque number. After a reconnect, a brain restart
        or an upgrade an earlier id may be unknown; then its outcome is unavailable, so check
        what actually happened before submitting the task again. An unknown id never answers
        for another task."""
        return await bridge.call("task_status", id=id)

    @m.tool()
    async def freefall_tasks() -> list[dict]:
        """List this session's active, queued, done and stopped tasks. Each has `outcome`:
        "needs_input" (done on a question for the user: bring it back to them), "completed",
        "stopped", or null while active or queued."""
        return await bridge.call("tasks")

    @m.tool()
    async def freefall_act(lines: list[str]) -> list[str]:
        """Run validated command lines in order through safety in the current mode. Coordinates are JPEG pixels."""
        return await bridge.call("act", lines=lines)

    @m.tool()
    async def freefall_point(instruction: str) -> list[str]:
        """Hand one short mouse step, e.g. 'Click the "Apply" button', to the pointer lane (Dexter).
        Its clicks, moves and scrolls run through safety in the current mode. Needs FREEFALL_POINTER
        and a client capturing one target app."""
        instruction = instruction.strip()
        if not instruction:
            # Otherwise the empty line reaches the command parser and comes back
            # as "invalid command batch", which names neither the tool nor the argument.
            raise ValueError("point needs an instruction, e.g. 'Click the \"Apply\" button'")
        quoted = instruction.replace("\\", "\\\\").replace('"', '\\"')
        return await bridge.call("act", lines=[f'point "{quoted}"'])

    @m.tool()
    async def freefall_decide(questions: list[Decision]) -> list[dict]:
        """Ask predicate, choice (options) or score (levels) questions about the screen without acting."""
        return await bridge.call("decide", questions=[q.model_dump() for q in questions])

    @m.tool()
    async def freefall_stop() -> dict:
        """Cancel the current task and pending commands. A fresh frame is required to resume."""
        return await bridge.call("stop")

    @m.tool()
    async def freefall_set_mode(mode: Mode) -> dict:
        """Select a supported input mode while idle. Only the app can grant drive consent."""
        return await bridge.call("set_mode", mode=mode)

    return m


def run(http):
    if not http:
        return build().run()
    host, port = http.rsplit(":", 1)
    if host != "127.0.0.1":
        raise ValueError("MCP HTTP requires 127.0.0.1")

    async def serve_http():
        # A shared local brain must survive individual stateless HTTP requests.
        bridge = Bridge(strict=_strict(None))
        try:
            await build(bridge, host, int(port), http=True).run_streamable_http_async()
        finally:
            await bridge.close()

    asyncio.run(serve_http())
