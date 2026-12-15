# house: t_7c616cfd — deployer-seat wording names the reviewer attestation for no-CI repos
# house: t_02d5f3a3 — that attestation is a reviewer-profile comment ON THE CARD naming the head (board leg)
"""Worker-context rendering for ``build_worker_context``: the capped markdown sections a spawned
worker reads about its task (header, attachments, prior attempts, parent handoffs, role
history, comments).

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached late-bound via
``_kb`` so monkeypatching ``kanban_db.<name>`` keeps working.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Optional

import hermes_cli.kanban_db as _kb

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Attachment, Comment, Task

# build_worker_context() caps, sized for a ~100k-char prompt with headroom.
_CTX_MAX_PRIOR_ATTEMPTS = 10      # most recent N prior runs shown in full
_CTX_MAX_COMMENTS       = 30      # most recent N comments shown in full
_CTX_MAX_FIELD_BYTES    = 4 * 1024   # per summary/error/metadata/result
_CTX_MAX_BODY_BYTES     = 8 * 1024   # per task.body (opening post)
_CTX_MAX_COMMENT_BYTES  = 2 * 1024   # per comment


def _relative_age(ts: Optional[int], now: Optional[int] = None) -> str:
    """``just now`` / ``18h ago`` / ``3d ago``; "" for a missing/invalid ts. An LLM
    reads a bare absolute timestamp as current fact — the relative age is what
    prompts a worker to re-verify stale sibling work."""
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return ""
    if now is None:
        now = int(time.time())
    delta = now - ts
    if delta < 60:  # includes negative = clock skew across machines; never claim "in the future"
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def _ctx_cap(s: Optional[str], limit: int = _CTX_MAX_FIELD_BYTES) -> str:
    """Truncate to ``limit`` chars with a visible ellipsis."""
    if not s:
        return ""
    s = s.strip()
    if len(s) <= limit:
        return s
    return s[:limit] + f"… [truncated, {len(s) - limit} chars omitted]"


def _ctx_stamp(ts: int, now: int) -> str:
    """``YYYY-MM-DD HH:MM`` plus a relative age when one is available."""
    disp = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    age = _relative_age(ts, now)
    return f"{disp}, {age}" if age else disp


def _ctx_metadata_line(metadata: Any) -> Optional[str]:
    if not metadata:
        return None
    try:
        return f"_metadata_: `{_ctx_cap(json.dumps(metadata, ensure_ascii=False, sort_keys=True))}`"
    except Exception:  # health: allow BLE001 -- context rendering never breaks on one bad payload
        return None


def _ctx_tail(items: list, cap: int, noun: str) -> tuple[list, Optional[str]]:
    """Keep the newest ``cap`` items; describe the omitted head, if any."""
    omitted = max(0, len(items) - cap)
    if not omitted:
        return items, None
    return items[-cap:], (
        f"_({omitted} earlier {noun}{'s' if omitted != 1 else ''} "
        f"omitted; showing most recent {cap})_"
    )


def _ctx_header(lines: list[str], task: Task) -> None:
    lines.append(f"# Kanban task {task.id}: {task.title}")
    lines.append("")
    lines.append(f"Assignee: {task.assignee or '(unassigned)'}")
    lines.append(f"Status:   {task.status}")
    if task.tenant:
        lines.append(f"Tenant:   {task.tenant}")
    lines.append(f"Workspace: {task.workspace_kind} @ {task.workspace_path or '(unresolved)'}")
    if task.max_runtime_seconds is not None:
        terminal_timeout = _kb._worker_terminal_timeout_env(
            task.max_runtime_seconds, os.environ.get("TERMINAL_TIMEOUT"),
        )
        effective_terminal_timeout = terminal_timeout or os.environ.get("TERMINAL_TIMEOUT")
        lines.append(f"Max runtime: {task.max_runtime_seconds}s")
        if effective_terminal_timeout:
            lines.append(f"Terminal timeout: {effective_terminal_timeout}s")
    if task.branch_name:
        lines.append(f"Branch:   {task.branch_name}")
    lines.append("")
    if task.body and task.body.strip():
        lines.append("## Body")
        lines.append(_ctx_cap(task.body, _CTX_MAX_BODY_BYTES))
        lines.append("")


def _ctx_attachments(lines: list[str], attachments: list[Attachment]) -> None:
    """Absolute on-disk paths so the worker's file tools read them directly
    (remote terminal backends need the attachments dir mounted)."""
    if not attachments:
        return
    lines.append("## Attachments")
    lines.append(
        "Files attached to this task. Read them with the file/terminal "
        "tools at the absolute paths below:"
    )
    for att in attachments:
        size_kb = max(1, (att.size + 1023) // 1024) if att.size else 0
        size_str = f", {size_kb} KB" if size_kb else ""
        ctype = f", {att.content_type}" if att.content_type else ""
        lines.append(f"- `{att.filename}`{ctype}{size_str} → `{att.stored_path}`")
    lines.append("")


def _ctx_prior_attempts(lines: list[str], conn: sqlite3.Connection, task_id: str, now: int) -> None:
    """Closed runs on this task (the active run is this worker), newest
    ``_CTX_MAX_PRIOR_ATTEMPTS`` in full, older ones as a one-line marker."""
    all_prior = [r for r in _kb.list_runs(conn, task_id) if r.ended_at is not None]
    shown, omitted_note = _ctx_tail(all_prior, _CTX_MAX_PRIOR_ATTEMPTS, "attempt")
    if not shown:
        return
    first_shown_idx = len(all_prior) - len(shown) + 1
    lines.append("## Prior attempts on this task")
    if omitted_note:
        lines.append(omitted_note)
    for offset, run in enumerate(shown):
        profile = run.profile or "(unknown)"
        outcome = run.outcome or run.status
        lines.append(
            f"### Attempt {first_shown_idx + offset} — {outcome} ({profile}, {_ctx_stamp(run.started_at, now)})"
        )
        if run.summary and run.summary.strip():
            lines.append(_ctx_cap(run.summary))
        if run.error and run.error.strip():
            lines.append(f"_error_: {_ctx_cap(run.error)}")
        meta_line = _ctx_metadata_line(run.metadata)
        if meta_line:
            lines.append(meta_line)
        lines.append("")


def _ctx_parent_results(lines: list[str], conn: sqlite3.Connection, task_id: str, now: int) -> None:
    """Done-parent handoffs: newest ``completed`` run's summary+metadata,
    falling back to ``task.result`` for pre-runs-table data. Stamped with a
    relative age so the worker re-verifies stale upstream results."""
    parent_rows = conn.execute(
        "SELECT parent_id FROM task_links WHERE child_id = ? ORDER BY parent_id", (task_id,),
    ).fetchall()
    wrote_header = False
    for pid in (r["parent_id"] for r in parent_rows):
        pt = _kb.get_task(conn, pid)
        if not pt or pt.status != "done":
            continue
        runs = [r for r in _kb.list_runs(conn, pid) if r.outcome == "completed"]
        runs.sort(key=lambda r: r.started_at, reverse=True)
        run = runs[0] if runs else None
        if not wrote_header:
            lines.append("## Parent task results")
            lines.append(
                "_Handoffs from upstream tasks, captured when each parent "
                "completed (see age below). These are point-in-time "
                "snapshots, not live state — if a result drives your "
                "current work and it's not recent, re-verify against the "
                "source before acting on it as current._"
            )
            wrote_header = True
        done_ts = run.ended_at if run is not None and run.ended_at else (pt.completed_at or None)
        age = _relative_age(done_ts, now)
        lines.append(f"### {pid}" + (f" (completed {age})" if age else ""))
        if run is not None and run.summary and run.summary.strip():
            lines.append(_ctx_cap(run.summary))
        elif pt.result:
            lines.append(_ctx_cap(pt.result))
        else:
            lines.append("(no result recorded)")
        meta_line = _ctx_metadata_line(run.metadata) if run is not None else None
        if meta_line:
            lines.append(meta_line)
        lines.append("")


def _ctx_role_history(lines: list[str], conn: sqlite3.Connection, task: Task, now: int) -> None:
    """The assignee's 5 most recent completed runs on OTHER tasks — implicit
    role continuity without wiring anything into SOUL.md / MEMORY.md."""
    if not task.assignee:
        return
    role_rows = conn.execute(
        "SELECT t.id, t.title, r.summary, r.ended_at "
        "FROM task_runs r JOIN tasks t ON r.task_id = t.id "
        "WHERE r.profile = ? AND r.task_id != ? "
        "  AND r.outcome = 'completed' "
        "ORDER BY r.ended_at DESC LIMIT 5", (task.assignee, task.id),
    ).fetchall()
    if not role_rows:
        return
    lines.append(f"## Recent work by @{task.assignee}")
    for row in role_rows:
        first = _kb._first_line(row["summary"], 200) or "(no summary)"
        lines.append(
            f"- {row['id']} — {row['title']} ({_ctx_stamp(_kb._to_epoch(row['ended_at']) or 0, now)}): {first}"
        )
    lines.append("")


def _ctx_card_repos_no_ci(conn: sqlite3.Connection, task) -> bool:
    """True when the card identifies a GitHub PR whose repo is on the
    ``kanban.pr_hold.no_ci_repos`` list (t_7c616cfd).

    Deliberately narrow: only PR URLs in the card's body or comments identify
    the repo — the same regex the respawn guard and pr_hold match with, so
    wording and gating never disagree about which card rides which repo. A
    card that names no PR keeps the DEFAULT (CI-green) wording: an unknown
    repo is never treated as CI-exempt. Late imports: this module loads inside
    kanban_db's own load; pr_hold pulls the dispatch package."""
    try:
        from hermes_cli import pr_pipeline as _pp
        from hermes_cli.kanban_db_dispatch.pr_hold import pr_repos_in_text
    except Exception:  # health: allow BLE001 -- the default wording is the safe degradation
        return False
    try:
        rows = conn.execute(
            "SELECT body FROM task_comments WHERE task_id = ?", (task.id,)
        ).fetchall()
    except Exception:  # health: allow BLE001 -- unreadable comments degrade to the default
        return False
    slugs = set(pr_repos_in_text(task.body or ""))
    for row in rows:
        try:
            slugs.update(pr_repos_in_text(row["body"] or ""))
        except Exception:  # health: allow BLE001 -- one odd comment row must not skew the wording
            continue
    return any(_pp.is_no_ci_repo(slug) for slug in slugs)


def _ctx_deployer_seat(lines: list[str], conn: sqlite3.Connection, task) -> None:
    """Ship-chain section for cards touching the deployer seat: the exact
    merge-gate command, the mergedAt-completion rule, and the deployer seat's
    standing instructions (``docs/pipeline-prompts/deployer.md``). Rendered
    only when a live ``kanban.reviewer_roles`` table exists AND the card is in
    the chain (assignee is the deployer, a ``pr-merged`` contract, or a
    landed deployer hand-off) — boards without the table read byte-identical
    contexts."""
    try:
        from hermes_cli import reviewer_roles

        decider, deployer = reviewer_roles.seat_profiles()
    except Exception:  # health: allow BLE001 -- seat rendering is advisory, never fatal to a context build
        return
    if not decider or not deployer:
        return
    assignee = (task.assignee or "").lower()
    in_chain = (
        assignee == deployer.lower()
        or getattr(task, "completion_contract", None) == "pr-merged"
        or _kb._latest_event(conn, task.id, "deployer_handoff") is not None
    )
    if not in_chain:
        return
    lines.append("## Deployer seat (kanban.reviewer_roles)")
    if assignee == deployer.lower():
        lines.append(f"You hold the deployer seat (`{deployer}`) on this board's ship chain.")
    else:
        lines.append(f"Ship-chain seats on this board: decider=`{decider}`, deployer=`{deployer}`.")
    ci_tail = (
        # t_7c616cfd: a repo without per-PR CI must never be told "CI must be
        # green" — a conscientious worker reading that sentence against
        # silence self-blocks or refuses to request review, a behavioral jam
        # no config flip clears. There the attestation form is the instruction.
        # t_02d5f3a3: the form is the BOARD leg — GitHub authorship is
        # identity-blind under the shared elight login, so the sufficient
        # attestation is a reviewer-profile comment ON THE CARD naming the head.
        "This repo is on kanban.pr_hold.no_ci_repos: no per-PR CI runs there — "
        "post your test evidence, request review, and the reviewer posts the "
        "attestation as a comment ON THIS CARD (board authorship is "
        "profile-bound; GitHub authorship is not) carrying the attestation "
        "marker and naming the final head sha; the deploy gate accepts only "
        "that board attestation (software-lifecycle, hermes-agent rule). "
        "Evidence tails still get posted on the PR; the board comment names "
        "the head and points at them. Never force-push or rewrite "
        "the reviewed branch."
        if _ctx_card_repos_no_ci(conn, task) else
        "CI must be green at the head you merge; never force-push or rewrite "
        "the reviewed branch."
    )
    lines.append(
        f"- Merge/ship ONLY through the gate: `cd ~/.hermes/hermes-agent; export "
        f"GH_TOKEN=\"$(gh auth token)\"; .venv/bin/python -m hermes_cli.deploy_gate "
        f"--repo <owner>/<repo> --pr <n> --task {task.id}` — merge only on GO (exit 0); "
        f"paste the `[gate]` evidence lines as a comment either way. {ci_tail}"
    )
    lines.append(
        "- Complete with metadata.published_pr = the exact PR URL; the card stays refused "
        "until GitHub reports mergedAt non-null, so an unmerged PR cannot close the card."
    )
    lines.append(
        "- Never deploy unreviewed code, invent or repair deploy steps, or touch "
        "production data beyond the card's literal steps (docs/ops/deploy-runbook.md)."
    )
    # Producer is reviewer_roles.deployer_seat_context(), which stores the
    # prompt_file body under 'prompt_text' (pinned by
    # test_seat_prompt_text_lands_under_the_documented_key). The old
    # 'deployer_prompt' lookup here read None for every board: header only,
    # prompt silently dropped (Levi, PR #183 round 2).
    prompt = reviewer_roles.deployer_seat_context().get("prompt_text")
    if prompt:
        lines.append("")
        lines.append("### Deployer seat instructions")
        lines.append(_ctx_cap(prompt.strip()))
    lines.append("")


def _ctx_comments(lines: list[str], comments: list[Comment], now: int) -> None:
    """Newest ``_CTX_MAX_COMMENTS`` comments. The explicit "comment from
    worker" framing stops an operator-controlled HERMES_PROFILE like
    "hermes-system" being read as a system directive above an
    attacker-influenceable body (defense-in-depth)."""
    shown, omitted_note = _ctx_tail(comments, _CTX_MAX_COMMENTS, "comment")
    if not shown:
        return
    lines.append("## Comment thread")
    if omitted_note:
        lines.append(omitted_note)
    for c in shown:
        # Render author with explicit "comment from worker" framing so operator-controlled HERMES_PROFILE
        # values like "hermes-system" or "operator" can't be misread by the next worker as a system
        # directive above the (attacker-influenceable) comment body. Defense-in-depth — the LLM-controlled
        # author-forgery surface was already closed in #22435. See #22452.
        safe_author = (c.author or "").replace("`", "")
        lines.append(f"comment from worker `{safe_author}` at {_ctx_stamp(c.created_at, now)}:")
        lines.append(_ctx_cap(c.body, _CTX_MAX_COMMENT_BYTES))
        lines.append("")
