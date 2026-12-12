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
3. Classifies each new event (below), renders the page, and **enqueues it into
   a durable delivery queue** (`plugin-data/kanban-gate-pager/pending.json`).
   Then the tick is done — it does not send.
4. Watermarks are keyed by the **resolved DB path**, not the slug: several
   slugs can pin one physical file (`HERMES_KANBAN_DB`), and a per-slug
   watermark would page those events once per slug.

## Delivery: a queue and a worker, never the tick thread

A worker thread started by the plugin drains the queue. It claims the oldest
due record, runs `hermes -p <send_profile> send --to matrix:<room> --file …
--json`, and demands a `message_id` in the JSON result — the notify-evan-matrix
ground truth; a send without an id is a failure, not a delivery. On success the
record leaves the queue; on failure it stays and retries with exponential
backoff (`retry_backoff_seconds` doubled per attempt, capped at
`max_retry_backoff_seconds`).

Why a queue and not inline sends: `on_kanban_dispatch_tick` fires on the
dispatcher thread, which runs every board one after another — a cold `hermes`
CLI start costs 5-7 s and a send up to `send_timeout_seconds`, so inline sends
would hold every board's dispatch behind each page.

Why the watermark may advance at enqueue time: the page is already durable in
`pending.json` before the watermark moves, so advancing can never strand a
page. The queue records are keyed `db-digest:event-id`, which also keeps the
"one page per card per gate entry" dedup (a crash between enqueue and
watermark write replays the rescan without duplicating a page). A crash
between claim and send redelivers after the claim goes stale
(`send_timeout_seconds` + 30 s). At-least-once is deliberate: duplicate pings
are recoverable; a silent gate is the failure this plugin exists to fix.

Mutual exclusion lives in the filesystem, not in a module lock: `flock` on
`queue.lock` (precedent: `hermes_cli/plugins_state.py`) plus an in-queue
`claimed_at` stamp, so plugin reloads that leave an old worker running — or a
second process sharing the file — still deliver each record once.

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

Dedup is per **gate entry**: the watermark + queue key page every *new*
blocking event, so unblock → re-block pages again (a fresh human wait), while a
parked card's later ticks — including respawn-guard events appended every tick
— see no new events and stay silent. Review requests addressed to an agent
reviewer (Levi) do not page; Evan reads those through the review lane.

Two classification calls, stated on purpose (the audit counted both, the card
build list left both out):

* `completion_blocked_empty_result` / `completion_blocked_hallucination` do
  **not** page. They mark a worker's *result* rejected by completion audit, not
  a card parked waiting on a human decision; the run re-queues automatically.
  If that re-queue ever proves silent in practice, adding both kinds is a
  branch on `build_page`'s kind chain.
* A breaker-parked card pages on `gave_up`; if an operator later classifies it
  in place (`block_task` on an already-blocked card appends a `blocked` event
  with a kind, `kanban_db.py:3164-3177`), the same parking pages a **second**
  time. Accepted: the second page carries the operator's classification, which
  is new information, and suppressing it would need cross-event state for no
  real gain.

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
    retry_backoff_seconds: 30        # doubled per failed attempt…
    max_retry_backoff_seconds: 900   # …capped here
    poll_seconds: 5                  # worker wake bound between sends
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
defaults. The delivery worker catches everything per iteration and outlives
any single bad send.

A failed send does **not** cost a page: the record stays in `pending.json`
and retries on backoff until the CLI reports a `message_id`, and the queue is
durable, so a gateway restart picks the same records up where they died
(`_maybe_resume_delivery` wakes the worker on every tick that finds queued
work — a homeserver outage drains itself once the transport recovers).
If Matrix stays down long enough to matter, the log carries every failed
attempt (`… returned no message_id …`, `… will retry`), and
`cat ~/.hermes/plugin-data/kanban-gate-pager/pending.json` shows what is
still owed.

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
