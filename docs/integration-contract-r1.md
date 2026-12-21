# V1.2-R1 integration contract

Baseline: `ui/v12-integration` @ `631971be2c76389725281de2de91c8f6ba1d6477`.
Aivela baseline: `v12-integration` @ `cdc93cce4298973ee5d6ed4851cbf3330fe64267`.
This file freezes the hooks, wire fields and file ownership for the R1 work
packages. It is the shared reference for Freefall for Windows and Aivela.

## 1. Runtime facts verified on this machine (2026-12-21)

- Windows 10.0.26300 x64, Rust 1.98.1 (gnullvm + llvm-mingw), Python 3.12.16.
- OpenCode pinned binary: `D:\tools\opencode-1.19.6\opencode.exe` (1.19.6).
- OpenCode 1.19.6 v2 API (verified against the running binary and the tagged source):
  - create: `POST /api/session` `{title?}` -> `{data:{id, ...}}`.
  - prompt: `POST /api/session/{id}/prompt`
    `{prompt:{text}, delivery:"steer"|"queue", resume:true, id?}` ->
    `{data:{admittedSeq, id, delivery, ...}}`.
    **`resume` must be `true` (or omitted) to schedule the agent loop; `resume:false`
    only durably admits the message and never runs the model.**
  - history: `GET /api/session/{id}/history` -> `{data:[durable events], hasMore}`.
  - events: `GET /api/session/{id}/event?after=<seq>` replays durable events after
    `seq`, then streams new durable events. Response headers can wait for the first
    event: never gate prompt submission on `open_events()` returning.
  - durable event types: `session.next.prompt.admitted`, `session.next.prompted`,
    `session.next.step.started`, `session.next.step.ended` (`finish`), `session.next.step.failed`,
    `session.next.tool.called`, `session.next.tool.success`, `session.next.tool.failed`,
    `session.next.text.started`, `session.next.text.delta` (live only),
    `session.next.text.ended`, `session.next.reasoning.*`, ...
    There is no durable `session.idle` on this stream. Turn completion is
    `session.next.step.ended` with `finish != "tool-calls"` and
    `GET /session/status` not listing the session as busy (or legacy `session.idle`
    for compatibility with older fakes).
  - interrupt: `POST /api/session/{id}/interrupt` -> 204.
  - status: `GET /session/status` (no `/api` prefix) -> `{sid:{type:"busy"}}` or `{}`.
  - The loopback client must set `httpx.AsyncClient(trust_env=False)`: the Windows
    system proxy otherwise answers 502 for 127.0.0.1.
  - Provider config: `opencode.json` `provider.deepseek` (npm
    `@ai-sdk/openai-compatible`, baseURL `https://api.deepseek.com/v1`,
    apiKey `"{env:DEEPSEEK_API_KEY}"`, model `deepseek-flash` with tool_call and
    attachment) + `model`/`small_model` = `deepseek/deepseek-flash`. The key is
    injected only into OpenCode's child environment (never in argv, URL, logs or
    config text). The MCP child must not receive the model key (clear it in the
    child entry and do not expose it through tools).
- Real DeepSeek checks: `POST /v1/chat/completions` with `deepseek-flash` works.
  The key file path is provided out of band; its contents are never printed,
  committed, put in prompts, or passed to subagents that do not need it.

## 2. Brain -> Rust owner channel

`freefall.server.serve(host, port, cfg, *, session_factory=None, session_hook=None)`
keeps the old positional signature. `session_hook`, when present, is an object
with optional awaitables `session_ready(session, host=..., port=...)` and
`session_closed(session)`. The hook is created by the public CLI from a generic
module reference (`--runtime-hook module:factory`, or `FREEFALL_RUNTIME_HOOK`);
the public package never imports Aivela. The factory receives `(cfg, host, port)`
and returns the hook. `Hub.websocket` calls `session_ready` only after the owner
proof succeeded and `session.create` completed, as a cancellable background task;
`session_closed` runs on disconnect and must clean up the runtime. Non-owner
sessions never start the runtime.

After a real owner session is created and the runtime is ready, the brain emits
on the owner WebSocket (never to the WebView/logs/prompt):

```json
{"type":"runtime.ready","data":{
  "generation": 3,
  "backend": "opencode",
  "control": {"host":"127.0.0.1","port":54321,"token":"<32+ printable chars>","origin":"<session id>"},
  "capabilities": {"pause":true,"resume":true,"revise":true,"cancel":true,
                   "stop_speaking":true,"target_tracking":true,"follow":true}
}}
```

and on teardown/failure `runtime.stopped` with `{"generation": n, "reason": "..."}`.
`session.emit` includes the `session` field. The token is per-runtime and is
never reused across generations.

## 3. Rust session worker / control bridge

- The worker accepts `runtime.ready` only when its brain connection was owner
  verified (`owner_token` was proven by `Client::start`) and `control.origin`
  equals the session id; host must be `127.0.0.1`/`localhost`, port 1..65535,
  token printable ASCII >= 32 chars, generation non-decreasing. Invalid or
  stale-generation messages are ignored. The token/endpoint never enters
  `UiState`, WebView JSON, or logs.
- `runtime.ready` and `runtime.stopped` are forwarded to the bridge thread as
  endpoint/generation updates; on disconnect/reconfigure/stop the worker clears
  the bridge endpoint and publishes `TaskState None` + capabilities all false
  immediately.
- The bridge owns the `Receiver<ControlRequest>` (no unconsumed `_control_rx`),
  a dedicated worker loop that prioritizes pending control requests over status
  polling, and a generation-tagged endpoint. Each request maps:
  `pause`->`pause`, `resume`->`resume`, `cancel`->`cancel`,
  `revise{instruction}`->`update` with `task_id`, `revision`, `instruction`,
  `request_id`; all include `origin` and the runtime token.
- ACK: `ok:true` value `{request_id, task_id, revision, accepted, phase}` becomes
  `UiCommand::ControlResult{task_id, revision, kind, accepted:true, error:None,
  phase}`; refusals become `accepted:false` with a bounded error and the last
  known phase. Only a matching current task id/revision updates task phase.
- Polling: `status` + `watch` (incremental since last seq) at 250 ms while a
  task is active, 500 ms idle; a failed poll publishes no task and all-false
  capabilities, never a stale task. Heartbeat requests keep stop responsive.
- Backend `TaskControlServer` revalidates the current task revision for every
  state-changing op (`pause`, `resume`, `update`, `cancel`) when the caller
  supplies a revision (the bridge always does); stale revisions are refused.
  `stop_speaking` is task-scoped but does not cancel the task.

## 4. Aivela production runtime

`aivela.integration.production:hook(cfg, host, port)` builds a hook that, after
the owner session is ready:

1. creates the product task store in `cfg.data_dir` and opens the journal;
2. derives the authorized scope from the real session target/app binding;
3. wires the real `session_act(session)`, `authorize`, `local_stop`, the
   `DesktopStateSubscriber` onto `session.elements`, MCP `(brain_port, token)`
   from the brain control endpoint file, and recovery;
4. calls `bootstrap` with `planner_backend=opencode`, DeepSeek provider/model,
   `opencode_bin`, the MCP config and the real credential injection;
5. publishes `runtime.ready` only after bootstrap succeeds; on failure emits
   `runtime.stopped` with the reason and releases every resource.

Default production settings for Aivela: backend `opencode`, provider
`deepseek`, model `deepseek-flash`, desktop_state and task_control enabled.
No silent fallback to the native planner. A reconnect/new owner generation
closes the old runtime before starting a new one; disconnect closes it.

Key source precedence: product Credential Manager key (delivered by the Rust
app as `DEEPSEEK_API_KEY` to the brain) > explicit test `AIVELA_DEEPSEEK_KEY_FILE`
handled by local acceptance scripts only > none (MissingKey, UI stays honest).
The key is never persisted in Settings.

## 5. File ownership

| Work package | Files |
|---|---|
| Main agent | public `freefall/server`, `freefall/cli.py`, Rust `main.rs`, `brain.rs`, `settings.rs`, Cargo/Python manifests, merge/sync |
| R1 | `src/aivela/integration/bootstrap.py`, `src/aivela/integration/production.py` (new), hook tests |
| R2 | `src/aivela/runtime/opencode/*`, `src/aivela/integration/mcp.py` provider config, provider tests |
| R3 | `clients/protocol/src/lib.rs`, `clients/windows-app/src/control_bridge.rs`, control parts of `session.rs` |
| R4 | `src/aivela/desktop_state/*`, `src/aivela/tasks/*`, `src/aivela/integration/follow.py`, `src/aivela/integration/task_control.py` |
| R5 | `src/freefall/audio/stt.py`, `clients/windows-app/src/audio.rs`, `tts.rs` |
| R6 | `floating.rs`, `placement.rs`, `overlay.rs`, `ui/floating.*`, `ui/overlay.html` |
| R7 | `scripts/acceptance/*`, `tests/` new files, verification report |

The model key path is never stored in any file, worktree, or commit.
