"""The kanban healer: self-heal cards that the crash breaker parked (card t_4765f873).

Evan's directive (2026-12-01): "I can't have agents crying to me because a
card is blocked on crashes. Kanban must be more self-healing." The dispatcher's
failure breaker parks a card in ``blocked`` after repeated worker crashes and
nothing ever unblocks it — until now. Plain code, no AI model anywhere.

Every dispatcher tick, :func:`heal_board` sorts each ``blocked`` card into one
of four groups:

1. **Deliberate** — no error recorded, or an explicit ``blocked`` event newer
   than any crash park (``kanban_block``, including a crash victim the worker
   then classified ``needs_input``/``dependency``). Never touched; a
   ``heal_deliberate`` log line is emitted for the future daily digest.
2. **Crash** — the newest block-relevant event is a breaker park
   (``gave_up``). Retry on an exponential ladder (defaults: 3, 9, 27 minutes;
   ``kanban.healer.*`` config), then give up: a ``heal_failed`` ERROR line, a
   plain-English comment, and the card stays blocked for a human. A human
   unblock resets the ladder.
3. **Shared failure** — ``kanban.healer.shared_failure_threshold`` or more
   blocked cards share one error fingerprint (the dispatcher's own
   :func:`hermes_cli.kanban_db_dispatch._error_fingerprint`). Instead of
   retrying each card, the healer opens ONE problem card in the eight-field
   incident format, pauses the crash-parked members, and releases them
   together when that card is done. Deliberately-blocked members are listed on
   the incident for blast-radius but only a human releases them.
4. **Out of budget** — ``Iteration budget exhausted``: no retry can help a
   card too big for one run. Comment once, route it back to its creator to
   split. Never retried.

Hard invariants:

* A quota/auth/rate-limit wall is never retried (``_RESPAWN_BLOCKER_RE`` plus
  the rate-limit wording stay off-limits — same doctrine as the dispatcher).
* A card whose parent is archived is never released (Evan's rule: it strands
  the child). Logged as ``heal_archived_parent`` and left alone.
* Retry state lives in the board database (``healer_task_state`` /
  ``healer_groups``), never in memory: a gateway restart loses nothing.
* ``dry_run=True`` writes NOTHING and changes no status; it only reports.

Log lines are machine-parseable by design, one fixed format per event:
``heal_retry board=<b> task=<id> attempt=<n> delay_s=<s> fingerprint=<fp>``
plus ``heal_failed``, ``heal_group``, ``heal_release``, ``heal_deliberate``,
``heal_quota``, ``heal_budget``, ``heal_archived_parent`` on logger
``hermes.kanban.healer``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from hermes_cli import kanban_db as _kb

logger = logging.getLogger("hermes.kanban.healer")

#: Author on every comment the healer writes, so idempotency checks and humans
#: can tell healer prose from agent prose.
HEALER_AUTHOR = "hermes-kanban-healer"

#: Worker ran out of steps — splitting is the only fix, never a retry.
_BUDGET_MARKER = "iteration budget exhausted"

#: Quota/auth wording the healer must never retry, mirroring the dispatcher's
#: own ``_RESPAWN_BLOCKER_RE`` doctrine (a quota wall clears with time, not
#: with more worker spawns — the dispatcher's rate-limit cooldown owns it).
_QUOTA_MARKERS = (
    "rate-limited",
    "quota wall",
    "payment required",
    "insufficient credits",
    "credit balance",
    "usage limit reached",
    "try again in",
    "reset in",
)

_LADDER_PHASES = ("waiting", "exhausted")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class HealerConfig:
    """``kanban.healer.*``. Evan's 2026-12-01 numbers: 3 retries, scaling
    factor 3 (3m, 9m, 27m); change the config, not the code."""

    enabled: bool = True
    max_retries: int = 3
    base_delay_seconds: float = 180.0
    delay_factor: float = 3.0
    shared_failure_threshold: int = 3

    def ladder_delays(self) -> list[float]:
        """Backoff delays in seconds: 180, 540, 1620 at the defaults."""
        return [
            self.base_delay_seconds * (self.delay_factor ** k)
            for k in range(max(0, int(self.max_retries)))
        ]


def healer_config() -> HealerConfig:
    """Read ``kanban.healer`` from the user config, falling back to defaults.
    Late-bound and fully guarded: healer settings must never break dispatch."""
    try:
        from hermes_cli.config import load_config_readonly
        raw = (load_config_readonly() or {}).get("kanban", {}).get("healer", {})
    except Exception:
        return HealerConfig()
    if not isinstance(raw, dict):
        return HealerConfig()
    base = HealerConfig()

    def _num(key: str, cast):
        try:
            if key in raw and raw[key] is not None:
                return cast(raw[key])
        except (TypeError, ValueError):
            pass
        return cast(getattr(base, key))

    return HealerConfig(
        enabled=bool(raw.get("enabled", base.enabled)),
        max_retries=max(0, _num("max_retries", int)),
        base_delay_seconds=max(1.0, _num("base_delay_seconds", float)),
        delay_factor=max(1.0, _num("delay_factor", float)),
        shared_failure_threshold=max(2, _num("shared_failure_threshold", int)),
    )


# ---------------------------------------------------------------------------
# Durable state
# ---------------------------------------------------------------------------

def ensure_healer_schema(conn: sqlite3.Connection) -> None:
    """Create the healer tables if absent. Both live in the board DB so retry
    state survives a gateway restart. Idempotent; harmless in dry-run (DDL
    only, never a row)."""
    with _kb.write_txn(conn):
        # One statement per execute: sqlite3.executescript() commits the open
        # write_txn transaction implicitly, which makes write_txn's COMMIT fail.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS healer_task_state (
                task_id        TEXT PRIMARY KEY,
                fingerprint    TEXT NOT NULL,
                phase          TEXT NOT NULL,
                attempts       INTEGER NOT NULL DEFAULT 0,
                delay_s        REAL NOT NULL DEFAULT 0,
                next_retry_at  REAL,
                last_action_at REAL NOT NULL,
                updated_at     REAL NOT NULL,
                last_event_id  INTEGER
            )"""
        )
        # Upgrade path for boards where a pre-release probe already created
        # the table (only empty tables exist in the fleet today): ALTER TABLE
        # ADD COLUMN is cheap and idempotent-guarded by pragma. The healer
        # never deletes its own task-state rows for a terminal-phase card, so
        # NULL only ever sits on rows written before the watermark existed;
        # such a row treats ANY unblocked event as a human reset, which is
        # exactly what the heal_failed comment promises the reader.
        cols = {r[1] for r in conn.execute(
            "PRAGMA table_info(healer_task_state)")}
        if "last_event_id" not in cols:
            conn.execute("ALTER TABLE healer_task_state"
                         " ADD COLUMN last_event_id INTEGER")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS healer_groups (
                fingerprint     TEXT PRIMARY KEY,
                board           TEXT,
                problem_task_id TEXT NOT NULL,
                opened_at       REAL NOT NULL,
                released_at     REAL,
                members         TEXT NOT NULL
            )"""
        )


def _read_optional(
    conn: sqlite3.Connection, sql: str, params: tuple = ()
) -> list:
    """Rows from a healer table that a dry run may legitimately not have
    created yet (DDL is a write). Any other OperationalError re-raises."""
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise


def _get_state(conn: sqlite3.Connection, task_id: str) -> Optional[dict]:
    rows = _read_optional(
        conn, "SELECT * FROM healer_task_state WHERE task_id = ?", (task_id,)
    )
    return dict(rows[0]) if rows else None


def _upsert_state(
    conn: sqlite3.Connection, task_id: str, *, fingerprint: str, phase: str,
    attempts: int, delay_s: float, next_retry_at: Optional[float],
    last_action_at: float, now: float,
) -> None:
    with _kb.write_txn(conn):
        conn.execute(
            "INSERT INTO healer_task_state (task_id, fingerprint, phase, attempts,"
            " delay_s, next_retry_at, last_action_at, updated_at, last_event_id)"
            " VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(task_id) DO UPDATE SET fingerprint=excluded.fingerprint,"
            " phase=excluded.phase, attempts=excluded.attempts,"
            " delay_s=excluded.delay_s, next_retry_at=excluded.next_retry_at,"
            " last_action_at=excluded.last_action_at, updated_at=excluded.updated_at,"
            " last_event_id=excluded.last_event_id",
            (task_id, fingerprint, phase, attempts, delay_s, next_retry_at,
             last_action_at, now, _event_watermark(conn, task_id)),
        )


def _delete_state(conn: sqlite3.Connection, task_id: str) -> None:
    with _kb.write_txn(conn):
        conn.execute("DELETE FROM healer_task_state WHERE task_id = ?", (task_id,))


def _event_watermark(conn: sqlite3.Connection, task_id: str) -> int:
    """Position in this task's event stream (id is AUTOINCREMENT, so newer
    actions always have a strictly larger id; ``created_at`` only has seconds
    resolution and cannot separate same-second actions)."""
    row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM task_events WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    return int(row[0])


def _human_unblocked_since(
    conn: sqlite3.Connection, task_id: str, state: dict
) -> bool:
    """True when someone OTHER than the healer unblocked *task_id* after the
    healer's last recorded action.

    The event payload carries no actor (``unblock_task`` writes a bare
    ``unblocked`` event), so the discriminator is position, not authorship:
    the healer stamps its own event-stream watermark on every state write,
    and in the terminal phases (``failed``/``budget``) the healer itself
    never calls ``unblock_task`` — an ``unblocked`` event newer than the
    watermark can only be a human/agent reset. (A NULL watermark on a
    pre-upgrade row counts any such event, matching the heal_failed comment's
    promise that "a human unblock resets the ladder".)
    """
    row = conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'unblocked'"
        " AND id > ? LIMIT 1",
        (task_id, int(state.get("last_event_id") or 0)),
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# Classification (pure reads — shared by the live pass and the dry-run CLI)
# ---------------------------------------------------------------------------

def _latest_block_event_kind(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """Kind of the newest block-relevant event: ``blocked`` (an agent or
    operator spoke on purpose), ``gave_up`` (the failure breaker parked it),
    ``unblocked``, or None (legacy board with no events)."""
    row = conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ?"
        " AND kind IN ('blocked', 'unblocked', 'gave_up')"
        " ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return row["kind"] if row is not None else None


def _has_archived_parent(conn: sqlite3.Connection, task_id: str) -> bool:
    """Evan's rule: a card whose parent is archived must never be released —
    it would strand. Parent links are rows in ``task_links``, not a column."""
    row = conn.execute(
        "SELECT 1 FROM task_links l JOIN tasks p ON p.id = l.parent_id"
        " WHERE l.child_id = ? AND p.status = 'archived' LIMIT 1",
        (task_id,),
    ).fetchone()
    return row is not None


def _error_fingerprint(error_text: str) -> str:
    """Dispatcher's own fingerprinter (same normalisation the systemic-error
    alert uses), imported late to keep the module import graph acyclic."""
    from hermes_cli import kanban_db_dispatch as _kbd
    return _kbd._error_fingerprint(error_text)


def _respawn_blocker_match(error_text: str) -> bool:
    from hermes_cli import kanban_db_dispatch as _kbd
    try:
        return _kbd._RESPAWN_BLOCKER_RE.search(error_text[:500]) is not None
    except Exception:
        return False


def classify_blocked(conn: sqlite3.Connection, task: dict) -> tuple[str, Optional[str], Optional[str]]:
    """Sort one ``blocked`` row into (group, fingerprint, latest_event_kind).

    ``group`` is one of ``archived_parent | deliberate | quota | budget |
    crash``. Order matters: Evan's archived-parent rule is checked FIRST, and
    an explicit ``blocked`` event newer than any breaker park makes the card
    deliberate even when a crash error is still stamped on it (the measured
    85-card pattern: breaker parks, the worker classifies ``needs_input``).
    """
    error = (task.get("last_failure_error") or "").strip()
    latest = _latest_block_event_kind(conn, task["id"])
    if _has_archived_parent(conn, task["id"]):
        return "archived_parent", None, latest
    if not error:
        return "deliberate", None, latest
    lowered = error.lower()
    if _BUDGET_MARKER in lowered:
        return "budget", _error_fingerprint(error), latest
    if any(m in lowered for m in _QUOTA_MARKERS) or _respawn_blocker_match(error):
        return "quota", _error_fingerprint(error), latest
    if latest == "gave_up":
        return "crash", _error_fingerprint(error), latest
    # Explicit 'blocked' (agent spoke after any crash) or a legacy row with no
    # events: the healer cannot tell intent from accident — never touch it.
    return "deliberate", _error_fingerprint(error), latest


# ---------------------------------------------------------------------------
# Heal pass
# ---------------------------------------------------------------------------

@dataclass
class HealResult:
    """Per-tick outcome. Every entry is a plain dict of the fields the log
    line carries, so tests and the CLI assert on data, not prose."""

    deliberate: list[dict] = field(default_factory=list)
    retried: list[dict] = field(default_factory=list)
    scheduled: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    groups_opened: list[dict] = field(default_factory=list)
    groups_released: list[dict] = field(default_factory=list)
    budget_routed: list[dict] = field(default_factory=list)
    quota: list[dict] = field(default_factory=list)
    archived_parent: list[dict] = field(default_factory=list)
    dry_run: bool = False

    @property
    def touched(self) -> list[str]:
        """Task ids whose rows this tick actually changed (dry-run: always
        empty — nothing is changed)."""
        if self.dry_run:
            return []
        ids = [r["task_id"] for r in self.retried]
        ids += [r["task_id"] for r in self.failed]
        ids += [r["task_id"] for r in self.budget_routed]
        for rel in self.groups_released:
            ids += list(rel["members"])
        return sorted(set(ids))

    def report_ids(self) -> list[str]:
        """Everything the pass engaged with — what ``DispatchResult.healed``
        publishes, including dry-run intent."""
        ids = [r["task_id"] for r in self.retried]
        ids += [r["task_id"] for r in self.scheduled]
        ids += [r["task_id"] for r in self.failed]
        ids += [r["task_id"] for r in self.budget_routed]
        ids += [r["task_id"] for r in self.quota]
        ids += [r["task_id"] for r in self.archived_parent]
        for grp in self.groups_opened + self.groups_released:
            ids += list(grp["members"])
        return sorted(set(ids))


_BLOCKED_SCAN_SQL = (
    "SELECT id, title, body, assignee, created_by, status,"
    " consecutive_failures, last_failure_error"
    " FROM tasks WHERE status = 'blocked' ORDER BY id"
)

_BUDGET_COMMENT = (
    "The kanban healer (the plain-code watchdog on the dispatcher's tick that "
    "retries cards workers crashed on) will not retry this card: the worker ran "
    "out of its per-run step budget ('Iteration budget exhausted'), and no "
    "retry fixes a card too big for one run. Reassigning this card to its "
    "creator so it can be split into smaller cards — the kanban board is the "
    "fleet's task queue and a card that outgrows one worker run blocks a lane "
    "for nobody's benefit."
)

_FAILED_COMMENT = (
    "The kanban healer gave up on this card after {attempts} crash-retries "
    "(backoff ladder {ladder}): the worker kept crashing with the same error, "
    "and its last error is stamped on this card (`last_failure_error`, plus "
    "the `gave_up` events above). The kanban board is the fleet's task queue; "
    "this card stays blocked so no more workers burn time on it. A human "
    "should read the error, fix the environment or reshape the card, then "
    "unblock it — a human unblock resets the healer's retry ladder."
)


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts))


def _problem_card_body(board: Optional[str], fingerprint: str, members: list[dict],
                       sample_error: str, opened_at: float, threshold: int) -> str:
    """One incident card in the eight-field ``incident-report`` format, with
    the plain-English rule honoured (every named thing gets a what/why)."""
    listing = "\n".join(
        f"- `{m['task_id']}` — {m['title']}"
        f"{' (crash-parked; auto-releases when this card is done)' if m['crash_eligible'] else ' (deliberately blocked; a human still releases it)'}"
        for m in members
    )
    board_name = board or "the default board"
    return f"""## Incident: shared kanban failure on board `{board_name}`

**Problem**: {len(members)} kanban cards are blocked at once with the same
error fingerprint (`{fingerprint}`). The kanban board is the fleet's task
queue; the dispatcher hands cards to worker agents and parks a card in
`blocked` when its worker keeps crashing. Many unrelated cards failing the
same way is one shared cause — a host, gateway, or model-access fault — not
{len(members)} separate card problems.

**Source**: unknown until investigated. The healer (the plain-code watchdog
on the dispatcher tick) detected the cluster; the raw error is quoted below.

> {sample_error}

**Impact felt at**: all {len(members)} cards below are stalled; their agents
cannot work, and the healer pauses its retry ladder for them while this card
is open.

**Measurable impact**: {len(members)} blocked cards sharing fingerprint
`{fingerprint}` (healer threshold: {threshold}).

**Hosts/services**: the Hermes gateway kanban dispatcher
(`hermes_cli/kanban_db_dispatch.py` — the code that hands cards to workers and
counts their crashes) on whatever host runs board `{board_name}`.

**Time of event**: healer first saw the cluster at {_iso(opened_at)}.

**Blast radius**: every card below, plus any new card crashing with this
fingerprint until this card is closed.

**Evidence** (member cards, in this board's database):

{listing}

Closing this card (done) releases the crash-parked members together;
deliberately blocked members need their own human unblock either way.

deliverable: none
"""


def _open_problem_card(
    conn: sqlite3.Connection, *, board: Optional[str], fingerprint: str,
    members: list[dict], sample_error: str, opened_at: float, threshold: int,
) -> str:
    return _kb.create_task(
        conn,
        title=f"Healer incident: shared kanban failure on board {board or 'default'} — {fingerprint[:60]}",
        body=_problem_card_body(board, fingerprint, members, sample_error, opened_at, threshold),
        assignee=None,
        created_by=HEALER_AUTHOR,
    )


def _release_member(conn: sqlite3.Connection, task_id: str) -> bool:
    """Unblock one crash-parked member back to its source phase."""
    return _kb.unblock_task(conn, task_id)


def heal_board(
    conn: sqlite3.Connection,
    *,
    board: Optional[str] = None,
    now: Optional[float] = None,
    config: Optional[HealerConfig] = None,
    dry_run: bool = False,
) -> HealResult:
    """One healer pass over this board's blocked cards. Called at the end of
    every dispatcher tick (single-writer lock already held) and by
    ``hermes kanban heal``. ``now`` is injectable for tests; ``dry_run``
    reports intent and writes nothing."""
    cfg = config or healer_config()
    result = HealResult(dry_run=bool(dry_run))
    if not cfg.enabled:
        return result
    now = time.time() if now is None else float(now)
    if not dry_run:
        # DDL is a write: a dry run never creates the tables. Reads below
        # treat a missing healer table as empty (``_read_optional``).
        ensure_healer_schema(conn)
        # Housekeeping (review round 1): a card that reached a terminal state
        # can never be healed again, but its ladder row used to linger
        # forever — e.g. a card whose retry succeeded and later completed.
        # Drop those rows so healer_task_state stays bounded without ever
        # touching a live ladder (waiting/exhausted rows sit on blocked or
        # running cards, never on done/archived ones).
        with _kb.write_txn(conn):
            conn.execute(
                "DELETE FROM healer_task_state WHERE task_id IN"
                " (SELECT id FROM tasks WHERE status IN ('done', 'archived'))"
            )

    from hermes_cli import kanban_db_dispatch as _kbd  # late: cycle + load

    rows = [dict(r) for r in conn.execute(_BLOCKED_SCAN_SQL)]
    open_groups = {
        g["fingerprint"]: dict(g)
        for g in _read_optional(
            conn, "SELECT * FROM healer_groups WHERE released_at IS NULL"
        )
    }

    # -- phase 1: classify, cluster, and open shared-failure groups ----------
    # Groups open BEFORE the per-card pass, so a card whose fingerprint just
    # joined a cluster is claimed by the group on the same tick instead of
    # first being handed a per-card ladder it will never climb.
    classified: dict[str, tuple[dict, str, Optional[str], Optional[str], Optional[dict]]] = {}
    cluster: dict[str, list[dict]] = {}
    for task in rows:
        tid = task["id"]
        group, fp, latest = classify_blocked(conn, task)
        state = _get_state(conn, tid)
        # A human unblock after the healer gave up (or routed a budget card)
        # resets that verdict: the card is being tried again on purpose. The
        # predicate is event-stream position, not the latest event kind: the
        # classic sequence is human unblock -> worker re-claims -> crash-park
        # again, so by the time the healer looks the latest event is already
        # ``gave_up`` and a kind-based check misses the reset entirely.
        if (state is not None and state["phase"] in ("failed", "budget")
                and _human_unblocked_since(conn, tid, state)):
            if not dry_run:
                _delete_state(conn, tid)
            state = None
        classified[tid] = (task, group, fp, latest, state)
        # Blast radius counts EVERY blocked card whose error carries a
        # fingerprint (quota walls and budget cards excepted — the cooldown
        # machinery owns the first, the second is a per-card condition):
        # the measured systemd-scope population was 8 cards that agents had
        # typed ``needs_input`` after the host refused to spawn. Clustering
        # on crash-classified cards alone would never have seen them.
        # ``crash_eligible`` marks the ones the healer may actually drive
        # (pause / per-card ladder); the rest are blast radius only.
        if fp and group not in ("quota", "budget"):
            cluster.setdefault(fp, []).append({
                "task_id": tid, "title": task.get("title") or tid,
                "crash_eligible": group == "crash",
            })

    held: dict[str, dict] = dict(open_groups)
    for fp, members in cluster.items():
        if len(members) < cfg.shared_failure_threshold or fp in held:
            continue
        sample = ""
        for m in members:
            row = conn.execute(
                "SELECT last_failure_error FROM tasks WHERE id = ?", (m["task_id"],)
            ).fetchone()
            if row is not None and row["last_failure_error"]:
                sample = row["last_failure_error"]
                break
        if not dry_run:
            problem_id = _open_problem_card(
                conn, board=board, fingerprint=fp, members=members,
                sample_error=sample, opened_at=now, threshold=cfg.shared_failure_threshold,
            )
            conn.execute(
                "INSERT INTO healer_groups (fingerprint, board, problem_task_id,"
                " opened_at, members) VALUES (?,?,?,?,?)"
                " ON CONFLICT(fingerprint) DO UPDATE SET board=excluded.board,"
                " problem_task_id=excluded.problem_task_id, opened_at=excluded.opened_at,"
                " members=excluded.members, released_at=NULL",
                (fp, board, problem_id, now,
                 json.dumps([m["task_id"] for m in members])),
            )
        else:
            problem_id = None
        held[fp] = {"fingerprint": fp, "problem_task_id": problem_id}
        result.groups_opened.append({"fingerprint": fp, "problem_task_id": problem_id,
                                     "members": [m["task_id"] for m in members]})
        logger.error("heal_group board=%s fingerprint=%s members=%d problem_task=%s",
                     board or "default", fp, len(members), problem_id)

    # -- phase 2: per-card pass ----------------------------------------------
    for tid, (task, group, fp, latest, state) in classified.items():
        if group == "archived_parent":
            result.archived_parent.append({"task_id": tid})
            logger.warning("heal_archived_parent board=%s task=%s action=left_blocked",
                           board or "default", tid)
            continue
        if group == "deliberate":
            result.deliberate.append({"task_id": tid})
            logger.info("heal_deliberate board=%s task=%s action=untouched",
                        board or "default", tid)
            continue
        if group == "quota":
            result.quota.append({"task_id": tid})
            logger.info("heal_quota board=%s task=%s action=left_blocked_fingerprint=%s",
                        board or "default", tid, fp)
            continue
        if group == "budget":
            if state is None or state["phase"] != "budget":
                if not dry_run:
                    _kb.add_comment(conn, tid, HEALER_AUTHOR, _BUDGET_COMMENT)
                    creator = task.get("created_by")
                    if creator and creator != task.get("assignee"):
                        _kb.assign_task(conn, tid, creator)
                    _upsert_state(conn, tid, fingerprint=fp or "", phase="budget",
                                  attempts=0, delay_s=0.0, next_retry_at=None,
                                  last_action_at=now, now=now)
                result.budget_routed.append({"task_id": tid, "creator": task.get("created_by")})
                logger.warning("heal_budget board=%s task=%s action=routed_to=%s",
                               board or "default", tid, task.get("created_by") or "creator_unknown")
            continue

        # -- crash group ----------------------------------------------------
        if fp in held:
            # Shared failure owns this card while the incident is open: no
            # per-card ladder. Pause crash-eligible members (deliberate ones
            # were classified out above and never get here).
            if state is None or state["phase"] != "paused":
                if not dry_run:
                    _upsert_state(conn, tid, fingerprint=fp or "", phase="paused",
                                  attempts=0, delay_s=0.0, next_retry_at=None,
                                  last_action_at=now, now=now)
            continue

        if state is not None and state["phase"] == "failed":
            continue  # terminal until a human unblocks (handled above)

        delays = cfg.ladder_delays()
        if state is None or state["fingerprint"] != (fp or "") or state["phase"] not in _LADDER_PHASES:
            # New park (or a different crash): start at rung 1 spacing.
            delay = delays[0] if delays else cfg.base_delay_seconds
            if not dry_run:
                _upsert_state(conn, tid, fingerprint=fp or "", phase="waiting",
                              attempts=0, delay_s=delay, next_retry_at=now + delay,
                              last_action_at=now, now=now)
            result.scheduled.append({"task_id": tid, "delay_s": delay, "fingerprint": fp})
            continue

        if state["phase"] == "exhausted":
            # The last allowed retry already fired and the card crashed again.
            # But first the same healthy-gap rule as the waiting phase: if
            # the card ran for longer than the whole ladder span before this
            # park, that is a NEW incident and gets a full fresh ladder —
            # without this check a park 30 days after the last retry fails
            # instantly, as if the ladder had just been climbed.
            attempts = int(state["attempts"])
            span = sum(delays) if delays else cfg.base_delay_seconds
            if attempts > 0 and (now - float(state["last_action_at"] or now)) > span:
                delay = delays[0] if delays else cfg.base_delay_seconds
                if not dry_run:
                    _upsert_state(conn, tid, fingerprint=fp or "", phase="waiting",
                                  attempts=0, delay_s=delay, next_retry_at=now + delay,
                                  last_action_at=now, now=now)
                result.scheduled.append({"task_id": tid, "delay_s": delay,
                                         "fingerprint": fp})
                continue
            if not dry_run:
                _upsert_state(conn, tid, fingerprint=fp or "", phase="failed",
                              attempts=attempts, delay_s=float(state["delay_s"]),
                              next_retry_at=None, last_action_at=now, now=now)
                _kb.add_comment(conn, tid, HEALER_AUTHOR, _FAILED_COMMENT.format(
                    attempts=attempts,
                    ladder=", ".join(f"{int(d // 60)}m" for d in delays) or "disabled",
                ))
                _kb._append_event(conn, tid, "heal_failed", {
                    "attempts": attempts, "fingerprint": fp, "board": board,
                })
            result.failed.append({"task_id": tid, "attempts": attempts, "fingerprint": fp})
            logger.error("heal_failed board=%s task=%s attempts=%d fingerprint=%s",
                         board or "default", tid, attempts, fp)
            continue

        # phase == 'waiting'
        if now < float(state["next_retry_at"] or now + 1):
            continue  # still inside the backoff window
        # Respect the dispatcher's own cooldowns: unblocking into an active
        # rate-limit or infrastructure cooldown churns the board without any
        # spawn happening. Wait for the next tick once the wall clears.
        guard = _kbd.check_respawn_guard(conn, tid, lane="ready")
        if guard in ("rate_limit_cooldown", "infrastructure_cooldown"):
            result.quota.append({"task_id": tid})
            logger.info("heal_quota board=%s task=%s action=deferred_guard=%s",
                        board or "default", tid, guard)
            continue
        attempts = int(state["attempts"])
        # Long healthy gap since the last fire: this is not a crash loop
        # anymore — restart the ladder instead of escalating.
        span = sum(delays) if delays else cfg.base_delay_seconds
        if attempts > 0 and (now - float(state["last_action_at"] or now)) > span:
            attempts = 0
        if attempts >= cfg.max_retries or not delays:
            # Can't normally happen (fires exhaust at the last rung) but stay
            # bounded: a miscounted ladder must never retry forever.
            if not dry_run:
                _upsert_state(conn, tid, fingerprint=fp or "", phase="failed",
                              attempts=attempts, delay_s=float(state["delay_s"]),
                              next_retry_at=None, last_action_at=now, now=now)
            result.failed.append({"task_id": tid, "attempts": attempts, "fingerprint": fp})
            logger.error("heal_failed board=%s task=%s attempts=%d fingerprint=%s",
                         board or "default", tid, attempts, fp)
            continue
        delay = float(state["delay_s"] or delays[0])
        new_attempts = attempts + 1
        if not dry_run:
            _release_member(conn, tid)
            if new_attempts >= cfg.max_retries:
                _upsert_state(conn, tid, fingerprint=fp or "", phase="exhausted",
                              attempts=new_attempts, delay_s=delay,
                              next_retry_at=None, last_action_at=now, now=now)
            else:
                next_delay = delays[new_attempts] if new_attempts < len(delays) else delays[-1]
                _upsert_state(conn, tid, fingerprint=fp or "", phase="waiting",
                              attempts=new_attempts, delay_s=next_delay,
                              next_retry_at=now + next_delay, last_action_at=now, now=now)
        result.retried.append({"task_id": tid, "attempt": new_attempts,
                               "delay_s": delay, "fingerprint": fp})
        logger.warning("heal_retry board=%s task=%s attempt=%d delay_s=%s fingerprint=%s",
                       board or "default", tid, new_attempts,
                       f"{delay:g}", fp)

    # -- shared-failure groups: release -------------------------------------
    for grp in _read_optional(
        conn, "SELECT * FROM healer_groups WHERE released_at IS NULL"
    ):
        grp = dict(grp)
        problem = _kb.get_task(conn, grp["problem_task_id"])
        if problem is None or problem.status not in ("done", "archived"):
            continue
        released: list[str] = []
        not_released: list[str] = []
        # Roster-driven, crash-eligibility-gated: completing the problem card
        # is the human judgement that the shared cause is fixed, so every
        # member the group CLAIMED with crash evidence releases together.
        # Members an agent re-blocked deliberately (latest block event
        # ``blocked``, e.g. typed ``needs_input`` after the host refused) are
        # blast radius only — the card's own rule says deliberate blocks are
        # never touched, and their incident-card listing tells the human to
        # unblock them once the cause is fixed. Guards: still blocked, no
        # archived parent (Evan's rule beats the release), deliberate block
        # spared, and still carrying the group's fingerprint — a card that
        # has since crashed with a different error has its own story now and
        # belongs to the per-card ladder.
        for mid in json.loads(grp["members"] or "[]"):
            mrow = conn.execute(
                "SELECT status, last_failure_error FROM tasks WHERE id = ?",
                (mid,),
            ).fetchone()
            if mrow is None or mrow["status"] != "blocked":
                continue  # human already moved it
            if _has_archived_parent(conn, mid):
                not_released.append(mid)
                logger.warning("heal_archived_parent board=%s task=%s action=left_blocked",
                               board or "default", mid)
                continue
            # Deliberate-block guard (re-check at RELEASE time, not merely at
            # open time: an agent may have re-typed the card while the
            # incident was open). Only breaker parks (``gave_up``) release;
            # an explicit ``blocked`` event or a legacy board without events
            # stays for its own human unblock.
            if _latest_block_event_kind(conn, mid) != "gave_up":
                not_released.append(mid)
                logger.info("heal_deliberate board=%s task=%s action=group_release_skipped",
                            board or "default", mid)
                continue
            if not mrow["last_failure_error"] or _error_fingerprint(
                mrow["last_failure_error"]
            ) != grp["fingerprint"]:
                not_released.append(mid)
                continue
            if not dry_run:
                _release_member(conn, mid)
                _delete_state(conn, mid)
            released.append(mid)
        if not dry_run:
            with _kb.write_txn(conn):
                conn.execute(
                    "UPDATE healer_groups SET released_at = ? WHERE fingerprint = ?",
                    (now, grp["fingerprint"]),
                )
        result.groups_released.append({"fingerprint": grp["fingerprint"],
                                       "members": sorted(released),
                                       "held": sorted(not_released),
                                       "problem_task_id": grp["problem_task_id"]})
        logger.info("heal_release board=%s fingerprint=%s problem_task=%s members=%s",
                    board or "default", grp["fingerprint"], grp["problem_task_id"],
                    ",".join(sorted(released)) or "none")

    return result


__all__ = [
    "HEALER_AUTHOR",
    "HealResult",
    "HealerConfig",
    "classify_blocked",
    "ensure_healer_schema",
    "heal_board",
    "healer_config",
]
