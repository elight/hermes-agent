"""Review auditor — 100% code, no model (kanban card t_1f2a243c).

Evan's spec, verbatim: "A review auditor that checks that (1) detects reviewer
crashes and retries the reviewer with exponential backoff, (2) checks all 4
reviewers have commented to give their feedback. ... Review auditor should be
100% code and not an LLM."

It reads ONLY fixed-format lines written by the launcher
(:mod:`hermes_cli.review_fanout`, via ``parse_fanout_log``) plus the card's
comments validated by :mod:`hermes_cli.review_format_check`. Regular
expressions on fixed lines, never free-form crash text.

Rules implemented (each maps to a test):

- crash: a seat process exited non-zero, or exited 0 without posting a valid
  comment — either way the review is a death.
- format: a comment counts only when it passes the format checker, which
  requires the bracketed tag to equal the comment's recorded author, so one
  reviewer cannot sign as another (``E_AUTHOR``).
- missing: exit with no comment at all.
- retry: 3 retries with factor 3 → 3, 9, 27 minutes, each logged
  ``review_retry ... WARNING``; exhaustion logs ``review_failed ... ERROR``
  and blocks the card.
- the auditor NEVER deletes comments; it simply does not count what it cannot
  attribute ("more comments are still useful because it's more review").
- when all four seats have counted reports, exactly ONE decider run launches
  (principal-engineer integrates the four reports and posts
  ``[<profile>] VERDICT: go|no-go``; ``approve`` = go and ``request changes``
  = no-go, matching the deployer gate built on t_c5701324).
- 3 consecutive no-go rounds escalate: the card is blocked and Evan is paged
  with a bare first-line mention comment; the next entry into review does not
  auto-launch.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Optional

from hermes_cli import review_fanout as _rf
from hermes_cli.review_fanout import FanoutRound
from hermes_cli.review_format_check import check_comment

logger = logging.getLogger(__name__)

__all__ = ["AUDITOR_AUTHOR", "ESCALATION_MENTION", "VERDICT_LINE_RE", "audit_tick"]

# Deployer contract (t_c5701324): the LAST line of this shape among the
# decider profile's comments wins; case-insensitive; ``approve`` is the legacy
# spelling of go, ``request changes`` the legacy spelling of no-go.
VERDICT_LINE_RE = re.compile(
    r"^\[(?P<profile>[a-z0-9][a-z0-9_-]*)\]\s*VERDICT:\s*"
    r"(?P<decision>go|approve|no-go|request changes)\b",
    re.IGNORECASE | re.MULTILINE,
)

# The auditor speaks as itself. "review-auditor" is not a seat profile, so its
# comments can never be consumed as reviewer reports.
AUDITOR_AUTHOR = "review-auditor"
ESCALATION_MENTION = "@evan:llmbox.tail291e4"

# Clocks lost across a dispatcher restart: a seat discovered alive after a
# restart restarts its timeout clock from first sight.
_seat_first_seen: dict[tuple[str, str, int], int] = {}


def _now(now: Optional[int]) -> int:
    return int(time.time()) if now is None else int(now)


def _task_row(conn, task_id: str):
    return conn.execute(
        "SELECT id, status, workspace_path FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()


def _comments_window(conn, task_id: str, profile: str, window_start: int, until_ts: int):
    """(any_comment, valid_report) by *profile* inside (window_start, until_ts].

    Only comments in this attempt's window are considered: an earlier
    attempt's comment can never satisfy a later attempt, and comments the
    auditor cannot attribute are left in place, merely uncounted.

    The lower bound is INCLUSIVE: timestamps carry one-second resolution, and
    a seat that posts in the same second its round opened (or its retry
    relaunched) is legitimate — excluding it would burn a retry on a report
    that exists. When the attribution is ambiguous within one second, credit
    the valid report; a review lost to clock granularity is the worse failure.
    """
    from hermes_cli import kanban_db as kb
    any_comment = False
    valid = False
    for c in kb.list_comments(conn, task_id):
        if c.author != profile:
            continue
        if not (window_start <= c.created_at <= until_ts):
            continue
        any_comment = True
        if check_comment(c.body, c.author) == []:
            valid = True
    return any_comment, valid


def _last_verdict(conn, task_id: str, profile: str, window_start: int, until_ts: int):
    """Normalised decision from the LAST matching VERDICT line, else None."""
    from hermes_cli import kanban_db as kb
    decision = None
    for c in kb.list_comments(conn, task_id):
        if c.author != profile or not (window_start <= c.created_at <= until_ts):
            continue
        for m in VERDICT_LINE_RE.finditer(c.body):
            if m.group("profile").lower() != profile.lower():
                continue  # a VERDICT line quoted under someone else's tag
            word = m.group("decision").lower()
            decision = "go" if word in ("go", "approve") else "no-go"
    return decision


def _window_start(rnd: FanoutRound, role: str, attempt: int) -> int:
    """Comment windows open at the previous attempt's death ts or the round's
    opening boundary, whichever is later — and include that second (see
    :func:`_comments_window`: second-granularity timestamps make a strict
    lower bound lose same-second reports)."""
    start = rnd.round_start_ts
    for (r, a), ex in rnd.exits.items():
        if r == role and a < attempt and ex["ts"] > start:
            start = ex["ts"]
    return start


def _post_comment(conn, task_id: str, body: str) -> None:
    from hermes_cli import kanban_db as kb
    try:
        kb.add_comment(conn, task_id, AUDITOR_AUTHOR, body)
    except Exception as exc:  # comment delivery must never kill the tick
        logger.error("review auditor comment delivery failed for %s: %s", task_id, exc, exc_info=True)


def _block_card(conn, task_id: str, reason: str) -> bool:
    """Park the card in ``blocked`` (sticky ``needs_input``).

    The kernel's ``block_task`` only accepts running/ready cards, and a
    review-parked card has no run to block. The sanctioned path is the same
    one a reviewer's return-to-implementer uses: ``reopen_review_task``
    (review -> ready, restores the implementer assignee), then
    ``block_task(kind='needs_input')`` parks it for a human — so a later
    unblock lands the card ready with the implementer, exactly where Evan's
    3-strikes escalation wants it. Already-blocked or departed cards are
    respected, never re-typed.
    """
    from hermes_cli import kanban_db as kb
    try:
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return False
        if row["status"] == "blocked":
            return True
        if row["status"] == "review" and not kb.reopen_review_task(conn, task_id):
            logger.warning("review auditor: reopen_review_task no-op for %s", task_id)
            return False
        if not kb.block_task(conn, task_id, reason=reason, kind="needs_input"):
            logger.warning("review auditor: block_task no-op for %s (status gate)", task_id)
            return False
        return True
    except Exception as exc:
        logger.error("review auditor block failed for %s: %s", task_id, exc, exc_info=True)
        return False


def _observe_exit(board, task_id: str, role: str, attempt: int, launch: dict,
                  cfg: dict, now: int) -> Optional[int]:
    """Return the exit code once this launch is done, else None (still alive).

    The live ``Popen`` is preferred; after a dispatcher restart, pid liveness
    stands in — a child that died while the auditor was not watching has an
    unknowable code and counts as a crash (code -1). A seat running past
    ``seat_timeout_seconds`` is SIGKILLed (code -9).
    """
    key = (task_id, role, attempt)
    pid = launch["pid"]
    proc = _rf._live_procs.get(key)
    if proc is not None:
        code = proc.poll()
        if code is None:
            first = _seat_first_seen.setdefault(key, now)
            if now - first > int(cfg["seat_timeout_seconds"]):
                proc.kill()
                code = proc.poll() if proc.poll() is not None else -9
            else:
                return None
    else:
        if _rf.pid_alive(pid):
            first = _seat_first_seen.setdefault(key, now)
            if now - first > int(cfg["seat_timeout_seconds"]):
                _rf.kill_pid(pid)
                code = -9
            else:
                return None
        else:
            code = -1
    _seat_first_seen.pop(key, None)
    _rf._live_procs.pop(key, None)
    _rf.append_fanout_line(
        board,
        f"review_exit task={task_id} role={role} attempt={attempt} pid={pid} code={code} ts={now}",
    )
    return code


def _handle_death(rnd: FanoutRound, conn, board, task_id: str, role: str,
                  attempt: int, reason: str, cfg: dict, now: int) -> None:
    """Retry ladder WARNING lines, then ``review_failed`` ERROR + block."""
    retries_used = attempt - 1
    if retries_used < int(cfg["retry_attempts"]):
        delay = int(cfg["retry_base_delay_seconds"]) * (int(cfg["retry_factor"]) ** retries_used)
        _rf.append_fanout_line(
            board,
            f"review_retry task={task_id} role={role} attempt={attempt} "
            f"delay_s={delay} reason={reason} ts={now}",
            level=logging.WARNING,
        )
        rnd.retries[(role, attempt)] = {"delay_s": delay, "reason": reason, "ts": now}
        rnd.relaunch_due[(role, attempt)] = now + delay
        return
    _rf.append_fanout_line(
        board,
        f"review_failed task={task_id} role={role} attempts={attempt} "
        f"last_reason={reason} ts={now}",
        level=logging.ERROR,
    )
    rnd.failures[role] = {"attempts": attempt, "last_reason": reason, "ts": now}
    _post_comment(
        conn, task_id,
        f"Review seat '{role}' died {attempt} times (last reason: {reason}); its report "
        f"was never counted, so this review cannot complete. The card is now blocked and "
        f"the fan-out will not retry it further. Seat transcripts live under this board's "
        f"review_logs/ directory; an operator can unblock the card to re-enter review.",
    )
    _block_card(conn, task_id, f"review seat '{role}' failed {attempt} attempts ({reason})")


def _relaunch_due(rnd: FanoutRound, conn, board, task_id: str, row,
                  roles: dict, cfg: dict, now: int) -> None:
    """Fire relaunches whose backoff has expired (seats and the decider)."""
    for (role, attempt), due_ts in sorted(rnd.relaunch_due.items()):
        if now < due_ts:
            continue
        if (role, attempt + 1) in rnd.launches:
            continue
        seat = roles.get(role)
        if seat is None:
            logger.error("review auditor: role %r vanished from the mapping; task=%s",
                         role, task_id)
            continue
        workspace = (row["workspace_path"] or "") if row is not None else ""
        try:
            _rf.relaunch_seat(
                task_id=task_id, role=role, seat=seat, board=board,
                workspace=workspace, attempt=attempt + 1,
            )
        except Exception as exc:
            # Infrastructure failure: the relaunch stays due; next tick retries.
            logger.error("review auditor relaunch failed task=%s role=%s: %s",
                         task_id, role, exc, exc_info=True)
            return


def _seat_state(conn, rnd: FanoutRound, board, task_id: str, row, role: str,
                profile: str, cfg: dict, now: int) -> str:
    """Advance one seat; returns waiting | satisfied | retrying | failed."""
    if role in rnd.failures:
        return "failed"
    attempt = rnd.latest_attempt(role)
    if attempt == 0:
        return "waiting"
    if (role, attempt) in rnd.retries:
        return "retrying"  # death already acted on; backoff owns this seat
    launch = rnd.launches[(role, attempt)]
    if (role, attempt) in rnd.exits:
        code = rnd.exits[(role, attempt)]["code"]
    else:
        code = _observe_exit(board, task_id, role, attempt, launch, cfg, now)
        if code is None:
            return "waiting"
        rnd.exits[(role, attempt)] = {"code": code, "pid": launch["pid"], "ts": now}
    if code != 0:
        _handle_death(rnd, conn, board, task_id, role, attempt, "crash", cfg, now)
        return "failed" if role in rnd.failures else "retrying"
    window_start = _window_start(rnd, role, attempt)
    until = rnd.exits[(role, attempt)]["ts"]
    any_comment, valid = _comments_window(conn, task_id, profile, window_start, until)
    if valid:
        return "satisfied"
    _handle_death(rnd, conn, board, task_id, role, attempt,
                  "format" if any_comment else "missing", cfg, now)
    return "failed" if role in rnd.failures else "retrying"


def _abandon_round(rnd: FanoutRound, conn, board, task_id: str, now: int) -> None:
    """Card left the review lane while seats ran (manual disposition):
    kill the seats, end the round, free the slot."""
    for (role, attempt), launch in rnd.launches.items():
        if (role, attempt) in rnd.exits:
            continue
        proc = _rf._live_procs.pop((task_id, role, attempt), None)
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=5)
                code = proc.returncode if proc.returncode is not None else -9
            except Exception:  # health: allow BLE001 -- kill raced process exit: recording the fallback -9 is the design
                code = -9
        else:
            _rf.kill_pid(launch["pid"])
            code = -1
        _rf.append_fanout_line(
            board,
            f"review_exit task={task_id} role={role} attempt={attempt} "
            f"pid={launch['pid']} code={code} ts={now}",
        )
        rnd.exits[(role, attempt)] = {"code": code, "pid": launch["pid"], "ts": now}
    _rf.append_fanout_line(
        board,
        f"review_failed task={task_id} role=card attempts=1 last_reason=left_review ts={now}",
        level=logging.ERROR,
    )
    rnd.failures["card"] = {"attempts": 1, "last_reason": "left_review", "ts": now}


def _escalate(rnd: FanoutRound, rounds: list[FanoutRound], conn, board,
              task_id: str, cfg: dict, now: int) -> None:
    """3-strikes rule (Levi's proposal, Evan agreed): after 3 no-go rounds,
    block the card and page Evan; the next entry into review does not launch."""
    rounds_count = _rf.no_go_tail(rounds)
    _post_comment(
        conn, task_id,
        f"{ESCALATION_MENTION} Review escalation: this card has now failed technical "
        f"review {rounds_count} times. Each round, the four reviewers (Correctness, "
        f"Test, Architect A, Architect B) filed reports and the decider "
        f"(principal-engineer) read them and issued a no-go verdict. The automatic "
        f"build/review loop is capped at {cfg['max_no_go_rounds']} failed rounds, so the "
        f"card is now blocked and re-entering review will NOT auto-launch — it needs "
        f"your decision.",
    )
    _block_card(conn, task_id, f"review failed {rounds_count} times (three no-go verdicts); Evan paged")
    _rf.append_fanout_line(
        board, f"review_blocked task={task_id} no_go_rounds={rounds_count} ts={now}",
    )
    rnd.blocked = {"no_go_rounds": rounds_count, "ts": now}


def _audit_round(rnd: FanoutRound, rounds: list[FanoutRound], conn, board,
                 cfg: dict, roles: dict, now: int) -> str:
    task_id = rnd.task_id
    row = _task_row(conn, task_id)
    if row is None:
        return "gone"
    if row["status"] != "review":
        _abandon_round(rnd, conn, board, task_id, now)
        return "left_review"
    seats = dict(_rf.reviewer_seats(roles))
    decider = roles.get("decider")

    # --- seats: observe exits, judge, retry ---
    for role, seat_row in seats.items():
        state = _seat_state(conn, rnd, board, task_id, row, role,
                            seat_row["profile"], cfg, now)
        if state == "failed":
            return "failed"
    if rnd.terminal:
        return "failed"

    _relaunch_due(rnd, conn, board, task_id, row, roles, cfg, now)

    # --- verdict gate: exactly one decider run, only on four counted reports ---
    if decider is None:
        logger.error("review auditor: no 'decider' row in the role mapping; task=%s", task_id)
        return "waiting"
    all_states = [
        _seat_state(conn, rnd, board, task_id, row, role, seat_row["profile"], cfg, now)
        for role, seat_row in seats.items()
    ]
    if not all(s == "satisfied" for s in all_states):
        # A tick with a seat mid-backoff must say so, not report plain
        # "waiting" — the retry ladder logs WARNING; the outcome mirrors it
        # so an operator (and the tests) can see retry is in flight.
        return "retrying" if "retrying" in all_states else "waiting"
    d_attempt = rnd.latest_attempt("decider")
    if d_attempt == 0:
        workspace = (row["workspace_path"] or "") if "workspace_path" in row.keys() else ""
        try:
            _rf.relaunch_seat(
                task_id=task_id, role="decider", seat=decider, board=board,
                workspace=workspace, attempt=1,
            )
            return "decider_launched"
        except Exception as exc:
            logger.error("review auditor: decider launch failed task=%s: %s", task_id, exc, exc_info=True)
            return "waiting"
    if ("decider", d_attempt) in rnd.retries:
        _relaunch_due(rnd, conn, board, task_id, row, roles, cfg, now)
        return "decider_retrying"
    launch = rnd.launches[("decider", d_attempt)]
    if ("decider", d_attempt) in rnd.exits:
        code = rnd.exits[("decider", d_attempt)]["code"]
    else:
        code = _observe_exit(board, task_id, "decider", d_attempt, launch, cfg, now)
        if code is None:
            return "decider_running"
        rnd.exits[("decider", d_attempt)] = {"code": code, "pid": launch["pid"], "ts": now}
    if code != 0:
        _handle_death(rnd, conn, board, task_id, "decider", d_attempt, "crash", cfg, now)
        return "failed" if rnd.failures else "decider_retrying"
    window_start = _window_start(rnd, "decider", d_attempt)
    decision = _last_verdict(conn, task_id, launch["profile"], window_start,
                             rnd.exits[("decider", d_attempt)]["ts"])
    if decision is None:
        _handle_death(rnd, conn, board, task_id, "decider", d_attempt, "missing", cfg, now)
        return "failed" if rnd.failures else "decider_retrying"
    _rf.append_fanout_line(board, f"review_verdict task={task_id} decision={decision} ts={now}")
    rnd.verdict = {"decision": decision, "ts": now}
    if decision == "no-go" and _rf.no_go_tail(rounds) >= int(cfg["max_no_go_rounds"]):
        _escalate(rnd, rounds, conn, board, task_id, cfg, now)
        return "escalated"
    return "verdict_go" if decision == "go" else "verdict_no_go"


def audit_tick(conn, board: Optional[str] = None, *, cfg: Optional[dict] = None,
               rounds: Optional[dict[str, list[FanoutRound]]] = None,
               now: Optional[int] = None) -> dict[str, str]:
    """One dispatcher tick of the auditor. Returns {task_id: outcome}.

    Fail-soft by contract: the dispatcher wraps this call, and every
    per-session step degrades to a log line rather than raising — a dead
    auditor must not stall the ready lane.
    """
    cfg = _rf.fanout_config() if cfg is None else cfg
    now = _now(now)
    if rounds is None:
        rounds = _rf.parse_fanout_log(board)
    if not rounds:
        return {}
    try:
        roles = _rf.load_roles()
    except Exception as exc:
        logger.error("review auditor: role mapping unreadable: %s", exc, exc_info=True)
        return {}
    outcomes: dict[str, str] = {}
    for task_id in sorted(rounds):
        hist = rounds[task_id]
        active = _rf.active_round(hist)
        if active is None:
            outcomes[task_id] = "terminal"
            continue
        outcomes[task_id] = _audit_round(active, hist, conn, board, cfg, roles, now)
    return outcomes
