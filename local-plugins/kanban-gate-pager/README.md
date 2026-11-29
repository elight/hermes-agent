# kanban-gate-pager

Pages Evan on Matrix for every kanban gate event that waits on a human.
Kanban card `t_89330a9a` (umbrella `t_3fcb6555`).

## The gap this closes

The approval-mention audit (`analyses/matrix-approval-mention-audit-2026-11-28`)
found **173 of 185 gate events** (blocked / review_requested / gave_up,
2026-11-23 → 11-28) never reached Matrix. Prompt rules did not fix it (2 of 120
complied after the 11-27 rule; 0 of 38 after `t_3fcb6555`) because the cause is
mechanical: the gateway notifier is subscription-gated and posts **nothing** on
`needs_input` blocks or breaker trips. Blocks are silent by design. A card that
parks waiting for a human is a hole in the board's silence budget, and the
SDLC v2 proposal puts every "Evan approves" step on this path.

This plugin is the machine-posted page: when a card enters a state where a
human is the critical path, one Matrix message goes out whose **line 1 is the
bare `@evan:llmbox.tail291e4.ts.net` mention** (the real `m.mentions` field —
the phone notifies), followed by the headline, the card's full title, the task
id, the board slug + display name, and the reason.

## How it works

Subscribes to `on_kanban_dispatch_tick` (fires in the dispatcher process —
here, the gateway's embedded dispatcher — once per board per tick, strictly
after the dispatch lock is released). Each tick:

1. Opens the board DB read-only (`PRAGMA query_only=1`) and reads
   `task_events` rows past a persisted watermark.
2. First sight of a board seeds the watermark at the event head: **history is
   never paged retroactively.**
3. Classifies each new event (below), renders the page, sends it through
   `hermes -p <send_profile> send --to matrix:<room> --file … --json`, and
   demands a `message_id` in the JSON result — the notify-evan-matrix ground
   truth. A send without an id is logged as a failure, not counted as delivered.
4. Watermarks are keyed by the **resolved DB path**, not the slug: several
   slugs can pin one physical file (`HERMES_KANBAN_DB`), and a per-slug
   watermark would page those events once per slug.

The watermark advances **after** the sends, so a crash mid-tick re-pages
rather than silently dropping a page. Duplicate pings are recoverable; a
silent gate is the failure this plugin exists to fix.

### What pages, and what never does

| Event kind | Pages when | |
| --- | --- | --- |
| `blocked` | payload `kind` is `needs_input`, `capability`, or untyped | the card is parked for a human |
| `block_loop_detected` | same kind filter | the card was escalated to `triage` for an operator |
| `gave_up` | always | the breaker exhausted the retry budget |
| `review_requested` | `reviewer` is a configured human (`evan`) | the review waits on Evan personally |
| `dependency_wait` | **never** | waiting on a card ≠ waiting on Evan |
| `transient` blocks | **never** | may clear on retry |
| `respawn_guarded`, `crashed`, `timed_out`, `status`, … | **never** | dispatcher bookkeeping, auto-retried |

Dedup is per **gate entry**: the watermark pages every *new* blocking event,
so unblock → re-block pages again (a fresh human wait), while a parked card's
later ticks — including respawn-guard events appended every tick — see no new
events and stay silent. Review requests addressed to an agent reviewer (Levi)
do not page; Evan reads those through the review lane.

## Why events-scanning and not the lifecycle hooks

`kanban_task_blocked` fires only for worker-driven blocks and carries no
`block_kind`; **`gave_up` and `review_requested` fire no lifecycle hook at
all** — they exist only as `task_events` rows. The events table is the single
complete surface for "a card now waits on a human", and it is exactly what the
gateway notifier itself reads.

## Configuration (`config.yaml`)

Everything has a default; the plugin pages with defaults when the section is
absent, so deployment is just enabling the plugin.

```yaml
kanban:
  gate_pager:
    enabled: true
    evan_mention: "@evan:llmbox.tail291e4.ts.net"   # must stay bare MXID, no formatting
    send_profile: ops
    room: "!1tS0ALgdYkJePogJYpXvB9oexwGWjN8SpdfzQbaRCng"   # ops home channel
    hermes_bin: hermes
    human_block_kinds: [needs_input, capability]
    human_reviewers: [evan]
    send_timeout_seconds: 60
```

## Declared private imports

Two, both from `hermes_cli.kanban_db`, same precedent as
`kanban-duplicate-gate` (`t_92f2a27c`):

* `kanban_db_path` — the pager must read the exact board DB the kernel writes;
  a re-derived path can never disagree with the writer.
* `read_board_metadata` — the board display name in the page must be the name
  the dashboard shows, from the same `board.json`.

Everything else is the public hook surface, stdlib `sqlite3`, and stdlib
`subprocess`.

## Failure posture

The hook is an observer: every exception is swallowed at the boundary with a
warning (a broken pager must never break a dispatch tick). Config unreadable →
defaults. Send fails → logged error with the target and the CLI output; the
watermark has already advanced, so **one failed send costs one page** — the
trade is deliberate (the alternative, re-paging on every tick until a send
succeeds, recreates the ping-storm the dedup requirement forbids). Recovery:
`hermes -p ops send` by hand, or bump nothing — the next gate event pages
again on its own.

## Tests

```
scripts/run_tests.sh tests/plugins/test_kanban_gate_pager.py          # GREEN
mv local-plugins/kanban-gate-pager{,.off}
scripts/run_tests.sh tests/plugins/test_kanban_gate_pager.py          # RED (no subscriber -> no pages)
mv local-plugins/kanban-gate-pager{.off,}
```

The sends are captured by pointing `hermes_bin` at a stub executable; the
tests assert argv and the exact message body (line 1 is the bare mention)
without touching Matrix.

## Deploy

1. Install this directory into the **default home's** `plugins/` (the gateway
   process runs the embedded dispatcher where the tick fires) and add
   `kanban-gate-pager` to `plugins.enabled` in `~/.hermes/config.yaml`.
2. Restart the gateway.
3. Verify live (the card's acceptance step): create a probe card on the
   scratch board `guard-probe`, `kanban_block` it with kind `needs_input`,
   wait one tick, confirm the page lands on the phone with `message_id`, then
   archive the probe.
