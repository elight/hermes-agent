# kanban-board-pause

Per-board kanban dispatch pause from any chat surface.

## Commands

| Command | Effect |
|---|---|
| `/kanban-pause` | Pause **all** boards (including ones created while paused) |
| `/kanban-pause <board>` | Pause one board (slug or display name, case-insensitive) |
| `/kanban-resume` | Lift everything |
| `/kanban-resume <board>` | Resume one board; if a global pause was active, every *other* board stays paused |

Semantics mirror the global `hermes pause` (ESTOP): new worker spawns stop on
the next dispatcher tick (~60s); **in-flight workers are never killed**.

Success prints `⏸️`/`▶️` status with the current pause set. A failure prints
`❌ …`, and the failure text is *also injected into the calling session* so
the current agent must respond to it. Injection needs the consent key:

```
plugins.entries.kanban-board-pause.allow_gateway_injection: true
```

## How it gates dispatch

The embedded gateway dispatcher enumerates its boards through one function,
`gateway.kanban_watchers_dispatcher._board_slugs`. The plugin wraps it: paused
slugs never enter the enumeration, which simultaneously stops board dispatch,
stops auto-decompose on that board, and keeps the "ready queue non-empty but
0 spawns" health probe quiet. The wrap is installed in every process that
loads this plugin and never raises.

There is no public core hook for this (checked 2026-11-27: no kanban tick hook
exists; `hermes plugins validate` flags the wrap, which is why this stays a
local plugin rather than a catalog submission — upstream would need a real
`paused` field on board metadata).

## State

`<kanban home>/kanban-board-pause/paused.json` (kanban home =
`HERMES_KANBAN_HOME` else the shared Hermes root — boards are fleet-shared
across profiles, so pauses must be too, NOT the profile home):

```json
{"version": 1, "updated_at": "…", "boards": {"<slug>|__all__": {"paused_at": "…", "reason": null}}}
```

Written atomically (temp file + `os.replace`). Missing file = nothing paused.
**Corrupt file = everything treated as paused** (ESTOP fail-safe doctrine);
the error names the file path. Fix by deleting the file or running
`/kanban-resume` (clears everything). Deleting `paused.json` is an operator
decision — the code never deletes it as a "repair".

### Format versions and migration

| Version | Dialect | This reader |
|---|---|---|
| 1 (current) | envelope: `{"version", "updated_at", "boards"}` | reads + writes |
| 0 (legacy, implicit) | bare boards mapping at the top level: `{"<slug>": {"paused_at", "reason"}, …}` | reads, migrates to v1 on read (atomic rewrite) |

Rules, learned the hard way on 2026-11-28 (board `island-of-misfit-cards`):
an estate-wide plugin push raised the format to v1 while a long-lived process
still running the v0 writer later cleared the pause list in the old dialect;
the v1 validator read the bare `{}` as corrupt and `/kanban-resume` failed.

- **A format change must ship its migration in the same change.** Bump
  `STATE_VERSION` and add `_MIGRATIONS[STATE_VERSION - 1]` together.
- **The reader accepts N-1 permanently, not once.** Desktop and web controls
  mean mixed plugin generations are steady state: an old-generation process
  can write its dialect at any time, so legacy reads must keep working after
  the "migration" rewrite has happened. v0 acceptance stays forever.
- **Migration rewrites are atomic and best effort.** Temp file + `os.replace`
  (same as every save); a failed rewrite logs and the read still succeeds; the
  original file is never deleted.
- **Unrecognizable state keeps the fail-safe.** Anything neither the current
  version nor a migratable one raises with the file path in the message, and
  the dispatcher gate treats dispatch as fully paused until it is repaired.

## Known limits

- External `hermes kanban daemon` (config `kanban.dispatch_in_gateway: false`)
  does not load plugins and ignores the pause. The embedded gateway dispatcher
  (default) honours it.
- Manual `hermes kanban dispatch` one-shots bypass the pause by design.
- A gateway restart keeps the pause (state is on disk) and the dispatcher
  honours it from its first tick.

## Tests

`tests/plugins/test_kanban_board_pause_state.py` — envelope reads, legacy v0
reads (and their atomic rewrite to the envelope), fail-safe on junk and on
unknown versions, migration never deletes the state file.
