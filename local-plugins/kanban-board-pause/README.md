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

The dialects are discriminated by the top-level `version` key — they are
mutually exclusive:

| Version | Dialect | This reader |
|---|---|---|
| 1 (current) | envelope: `{"version": int in 1..STATE_VERSION, "updated_at", "boards"}` | reads + writes |
| 0 (legacy, implicit) | bare boards mapping at the top level, **no `version` key**: `{"<slug>": {"paused_at", "reason"}, …}` | reads, migrates to v1 on read (atomic rewrite) |

A top-level `version` key **always** means the envelope dialect. An explicit
version outside `1..STATE_VERSION` (0, negative, a future value, a bool or
string, or missing/non-dict `boards`) is unrecognizable and fails safe — the
reader never re-wraps a file it does not understand. (Review round 1 caught a
one-step migration lookup doing exactly that: `{"version": 0, "boards": X}`
got wrapped as if bare, silently dropping X from the pause set — an
under-pause, the one failure mode the ESTOP doctrine forbids.)

Rules, learned the hard way on 2026-11-28 (board `island-of-misfit-cards`):
an estate-wide plugin push raised the format to v1 while a long-lived process
still running the v0 writer later cleared the pause list in the old dialect;
the v1 validator read the bare `{}` as corrupt and `/kanban-resume` failed.

- **A format change must ship its migration in the same change.** Bump
  `STATE_VERSION` and register `_MIGRATIONS[N]` (`N` = the old
  `STATE_VERSION`) together. Each entry turns dialect `N` into dialect
  `N+1` **exactly**; the loader applies the steps in a loop, so the oldest
  dialect walks the whole chain (`0 -> 1 -> … -> STATE_VERSION`) and a bump
  only ever registers one step. Every step's output shape is verified before
  the next runs.
- **The reader accepts N-1 permanently, not once.** Desktop and web controls
  mean mixed plugin generations are steady state: an old-generation process
  can write its dialect at any time, so legacy reads must keep working after
  the "migration" rewrite has happened. v0 acceptance stays forever.
- **Migration rewrites are atomic and best effort.** Temp file + `os.replace`
  (same as every save); a failed rewrite logs and the read still succeeds; the
  original file is never deleted.
- **Unrecognizable state keeps the fail-safe.** Anything neither a recognized
  version nor stepwise-migratable raises with the file path in the message,
  and the dispatcher gate treats dispatch as fully paused until it is
  repaired.

## Known limits

- External `hermes kanban daemon` (config `kanban.dispatch_in_gateway: false`)
  does not load plugins and ignores the pause. The embedded gateway dispatcher
  (default) honours it.
- Manual `hermes kanban dispatch` one-shots bypass the pause by design.
- A gateway restart keeps the pause (state is on disk) and the dispatcher
  honours it from its first tick.

## Tests

`tests/plugins/test_kanban_board_pause_state.py` — envelope reads, legacy v0
reads (and their atomic rewrite to the envelope), the stepwise chain (v0
walks `0 -> 1 -> 2` when a v2 bump is registered; a missing or broken step
fails safe), explicit-version envelopes outside `1..STATE_VERSION` failing
safe without touching the file, fail-safe on junk and unknown versions, and
migration never deleting the state file.

## Deployment

Merging this directory deploys nothing — see `local-plugins/README.md`. The
deploy route for `local-plugins/*` is an open decision (follow-up card); until
it lands, keeping the live copies current is a manual op.
