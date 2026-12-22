# V2-R1 / V2-UI Presentation Contract (frozen v1)

Date: 2026-12-22
Producer: `freefall.computer_use.presentation.PresentationHub` (fed by
`ComputerUseGateway` and the loopback `TaskControlServer` watch stream).
Consumer: the Windows app control bridge (`control_bridge.rs`) → session
worker (`PublishPresentation` → `SessionEvent::Overlay`) → overlay WebView;
the floating shell keeps using the existing task/status snapshot.
Fixtures: `docs/v2/fixtures/presentation/*.json` (valid events plus
`invalid_cases.json`). Both producer and overlay validation must stay in
sync with these files.

## Envelope

```json
{
  "schema_version": 1,
  "event_id": "evt_42",
  "kind": "action.started",
  "seq": 42,
  "session_generation": 1797869800000,
  "scope_generation": 0,
  "ts": 1797869800.123,
  "task_id": "t_1",
  "task_revision": 2,
  "action_id": "a_7",
  "target": {
    "entity_id": "e_2",
    "window_id": "win_2",
    "state_revision": 18,
    "rect": {"x": -1280, "y": 200, "w": 80, "h": 30},
    "coordinate_space": "global_physical_px",
    "visible": true
  },
  "presentation": {"label": "正在填写", "ttl_ms": 900},
  "outcome": null
}
```

Rules:

- `seq` is strictly increasing for one hub/session generation; old upserts
  with `seq <= clearedSeq` or an older `generation` are dropped by the
  overlay. `session_generation` is unique per runtime start (production uses
  epoch milliseconds) so a restarted runtime replaces old annotations.
- `target.rect` is in **global physical pixels** (`coordinate_space:
  "global_physical_px"`) and comes from the gateway's structured entity frame,
  never from model coordinates. When the target is occluded/offscreen/gone the
  producer sets `visible: false` and `rect: null`; no geometry is invented.
- `presentation.label` is plain, single-line text, control characters removed,
  bounded (120 chars for labels; overlay caps rendering to two lines). No
  typed secret value (`set_value` content), password, token or raw model log
  ever enters an event.
- `outcome` is `verified`, `executed_unverified`, `failed`, `unknown`,
  `refused`, `stale`, `ambiguous` or `needs_confirmation` (never `null` on
  `action.result`). Only `verified` is shown as success; `unknown` and
  `executed_unverified` are never green success.
- `scope.reset` / `annotation.clear` clear live annotations; the UI filters by
  generation/seq and never revives an old event.

## Event kinds

| kind | Fields | UI behavior |
|---|---|---|
| `task.phase` | `task_id`, `task_revision`, `phase`, `presentation` | Task pill/status only; not a permission change. |
| `action.started` | `action_id`, `target`, `presentation` | Automatic short outline + virtual AI pointer + label for visible targets; invisible/occluded targets show in the task pill only. |
| `action.result` | `action_id`, `target`, `presentation`, `outcome` | `verified` → brief success outline; `failed` → danger outline; `unknown`/`unverified` → warning outline; invisible target → remove the started pointer. |
| `annotation.upsert` | `annotation` (`annotation_id`, `entity_id`, `window_id`, `state_revision`, `rect`, `visible`, `kind`, `style`, `label`, `follow`, `ttl_ms`, `generation`, `seq`) | Draw bounded annotation primitive on the entity; `follow` keeps it on the moving entity until expiry/removal. |
| `annotation.remove` | `annotation_id`, `task_id`, `reason` | Remove one annotation. |
| `annotation.clear` | `task_id`, `reason`, `generation`, `seq` | Clear annotations issued up to `seq`. |
| `scope.reset` | `reason`, `scope_generation` | Clear all annotations and reset the generation gate. |
| `needs_confirmation` | `action_id`, `presentation` | Surface the existing trusted confirmation flow; an overlay annotation can never open/approve a confirmation. |

## Allowed visual vocabulary

- `kind`: `outline` (default), `highlight`, `pointer`, `arrow`, `text`,
  `region`. Unknown values fall back to `outline`.
- `style`: `accent` (default), `info`, `success`, `warning`, `danger`.
  Unknown values fall back to `accent`. `confirm` is not a style.
- `ttl_ms`: annotations 500–8000 ms; action feedback 900 ms (result warnings
  may extend to 1200 ms). `follow` annotations are refreshed from fresh
  observations and removed immediately when the entity turns stale/gone.
- Limits: ≤ 8 annotations per task and ≤ 16 visible globally (producer
  refuses more; overlay also evicts oldest beyond 16). Action labels never
  wait for animation before the next action is dispatched.

## Model-facing tool (`desktop_annotate`)

Registered in structured mode with the other `desktop_*` tools (see
`docs/v2/v2-mcp-tools.json`):

```json
{"op": "upsert", "entity_id": "el_012", "kind": "arrow", "style": "warning",
 "label": "这里的公式似乎计算有误，请核对。", "follow": true, "ttl_ms": 4000}
```

Allowed keys: `op` (`upsert`/`remove`/`clear`), `entity_id`,
`annotation_id`, `kind`, `style`, `label` (≤ 240 chars), `follow` (bool),
`ttl_ms` (500–8000). The model cannot pass window handles, trusted rects,
task/revision/scope/tokens, HTML, or a confirmation style. `TaskControlServer`
builds the trusted `TaskContext` from the authenticated origin's active
binding; the gateway resolves the entity in the current registry and refuses
stale/ambiguous/password-like targets. Annotations are guidance only: they
never write to the desktop, never enter the journal as actions and never
confirm anything.

## Watch transport

`TaskControlServer` appends each presentation event to the existing `watch`
stream as `{"seq": <watch seq>, "kind": "<event kind>", "presentation": {...}}`
bounded by the existing ring buffer; `status` also carries a compact
`computer_use` summary and `recovery` options. `control_bridge.rs` translates
watch events via `presentation_overlay_command` into bounded overlay commands
(`category: "action" | "annotation" | "system"`) and sends them through
`UiCommand::PublishPresentation`; the session worker re-validates id, rect,
label, kind, style and TTL before emitting `SessionEvent::Overlay`.

- `feedback_mode = quiet` filters `category == "action"` overlay feedback in
  the UI; confirmations, Stop, task status and errors are never filtered.
- On runtime disconnect/replacement the bridge clears annotations of the lost
  generation (`clear`, `seq: u64::MAX`); the next runtime has a newer
  `session_generation`, so its feedback appears normally and old events can
  never revive.
- The overlay itself is click-through, read-only and never executes input.

## Fixture checks

`tests/test_computer_use_r1_v2.py` validates every fixture file for required
fields and bounds; `control_bridge.rs` unit tests validate the translation of
started/result/annotation events and the invisible-target rule; overlay HTML
validates generation/seq/kind/style and draws only Canvas primitives/plain
text. A dev-only fixture playback page lives under
`scripts/acceptance/ui_fixture/` (not linked from the production app).
