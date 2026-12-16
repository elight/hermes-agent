"""Deliverable gate for Kanban completion transitions (Evan's ruling 2026-11-28).

A run that produces nothing durable must not close or hand off its card. This
kernel gate refuses ``complete_task`` / ``request_review`` when the card's
latest run shows no work product, so the rule cannot be skipped by skill text.

PASS when the card carries a ``deliverables:`` manifest and EVERY entry
verifies, or (no manifest) when the floor is met by any of:

* a ``task_attachments`` row created inside the current run window;
* new commits in the card's workspace repo since the run started;
* a GitHub PR URL in a comment, the summary/result prose, or metadata values;
* cards created by this task inside the run window (orchestrator output);
* a file declared in the transition's ``metadata["artifacts"]`` that exists on
  disk — the completion txn stages it into attachments after this gate reads
  (F4: the gate's own primary rescue must clear its own floor);
* the sentinel ``deliverable: none`` on a line of its own in the card body or
  a comment, outside code fences — the escape hatch for decision-only/ruling
  cards. Prose that quotes the rule does NOT count (review round 2, F1).

A declaration binds only as a fenced block whose ``deliverables:`` head line
is inside the fence, in the card body or any comment — unfenced prose is an
example, never a contract (this design discussion quotes such examples)::

    ```
    deliverables:
      commit: docs/shape-v5.md
      attach: hermes-shape-v5.pdf
    ```

``commit:<path>`` must appear in the workspace repo's commits since the run
started; ``attach:<name>`` must match a card attachment (collision renames
``<stem>_N.<ext>`` count as the declared name). A failed entry refuses the
transition and names exactly which entry failed. A sentinel does NOT override
a failed manifest — declared promises outrank the escape hatch.

With no manifest the floor decides, and the run's metadata records
``deliverables_warning: "no manifest"`` so reviewers see which cards skipped
declaring. Refusals are retryable: the gate runs before the write txn, stamps
only an audit event, and raises :class:`NoDeliverableError` (a ``ValueError``,
so tool wrappers report a recoverable error — never a run failure).
``force=True`` (operator/dashboard override) and review approvals are exempt
— completing from live ``review`` status (unclaimed/dashboard) or from a run
whose ``claimed`` event has ``source_status: "review"`` (dispatched reviewer,
whose claim already flipped the card to ``running``). Cards whose
``completion_contract`` names a PR defer to the acceptance machinery, which
already refuses that transition without exact-head CI evidence.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from typing import Any, Iterable, Optional

_log = logging.getLogger(__name__)

# Same shape as kanban_db_dispatch's active-PR guard regex (kept local: the gate
# must not pull the dispatcher's import graph into kanban_db's module load).
_PR_URL_RE = re.compile(r"https?://github\.com/[^/\s]+/[^/\s]+/pull/\d+")
# The sentinel is a STANDALONE-LINE declaration: a line whose whole content is
# `deliverable: none` / `deliverables: none` (case-insensitive, tolerant
# spacing). Deliberately NOT a prose substring — cards quote this rule and
# paste this gate's refusal text, and a substring match disarms the gate on
# exactly the cards it exists to catch (review round 2, F1).
_SENTINEL_RE = re.compile(r"^\s*deliverables?\s*:\s*none\s*$", re.IGNORECASE)
_MANIFEST_HEAD_RE = re.compile(r"^\s*deliverables?\s*:\s*$", re.IGNORECASE)
_MANIFEST_ENTRY_RE = re.compile(r"^\s+(commit|attach)\s*:\s*(\S.*?)\s*$", re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")

NO_MANIFEST_WARNING_KEY = "deliverables_warning"
NO_MANIFEST_WARNING = "no manifest"

_GIT_TIMEOUT_S = 5
_GIT_LOG_LIMIT = 400

_RESCUE = (
    "Attach the work products (kanban_complete artifacts / kanban_attach / CLI attach) "
    "or commit them to the card's workspace repo; if this card produces nothing "
    "shareable, add a comment with a line that is exactly `deliverable: none` "
    "(on its own line — quoting this rule inside prose does not count). "
    "Nothing changed on the card — fix and call again (this refusal is not a run failure)."
)

_EVENT_KINDS = {
    "complete": "completion_blocked_no_deliverable",
    "review": "review_request_blocked_no_deliverable",
}
_ACTIONS = {"complete": "Completion", "review": "Review handoff"}


class NoDeliverableError(ValueError):
    """Transition refused: no durable work product (and no manifest/sentinel)
    for the card's latest run. A ``ValueError`` so tool error handlers treat
    it as recoverable; the card is untouched and the call can be retried."""

    def __init__(self, task_id: str, *, verb: str, failures: list[str], manifest: bool):
        self.task_id = task_id
        self.verb = verb
        self.failures = list(failures)
        self.manifest = manifest
        detail = (
            "declared deliverables not verified: " + "; ".join(failures)
            if manifest else
            "no durable work product found for this run (" + ", ".join(failures) + ")"
        )
        super().__init__(
            f"{_ACTIONS.get(verb, 'Transition')} of {task_id} refused — {detail}. {_RESCUE}"
        )


def gate_deliverable(
    conn, task_id: str, verb: str, *, prose: Iterable[Optional[str]] = (),
    metadata: Optional[dict] = None, force: bool = False,
    verified_cards: Optional[Iterable[str]] = None,
) -> Optional[dict]:
    """Refuse the transition when the run left no durable work product.

    Returns the (possibly warning-stamped) metadata dict to use downstream.
    Raises :class:`NoDeliverableError` on refusal — before any state change.
    """
    from hermes_cli.kanban_db import write_txn  # lazy: kanban_db imports this module

    row = conn.execute(
        "SELECT status, body, workspace_path, current_run_id, started_at, created_at, "
        "result, completion_contract FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    if row is None or force:
        return metadata
    contract = (row["completion_contract"] or "").strip()
    if contract and contract != "local-only" and verb == "complete":
        # PR-acceptance contract: prepare_acceptance/record_acceptance own
        # this transition (exact-head CI evidence, else False + a retry
        # receipt) — a stronger, machine-verified requirement than the floor.
        # The floor must not preempt that verdict with an exception; same
        # classification as prepare_acceptance (surfaced by
        # test_kanban_pr_acceptance, which passes at main).
        return metadata
    if verb == "complete" and (
        row["status"] == "review" or _run_claimed_from_review(conn, task_id, row)
    ):
        return metadata  # review approval: the reviewer is the record
    since = _run_window_start(conn, task_id, row)
    comment_bodies = [r["body"] for r in conn.execute(
        "SELECT body FROM task_comments WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()]
    manifest = _parse_manifest([row["body"] or "", *comment_bodies])
    if manifest is not None:
        failures = _verify_manifest(conn, task_id, manifest, row["workspace_path"], since,
                                    metadata)
        if failures:
            _refuse(conn, write_txn, task_id, verb, failures, manifest=True, since=since)
        return metadata
    failures = _floor_failures(
        conn, task_id, row, since, comment_bodies, prose=prose, metadata=metadata,
        verified_cards=verified_cards,
    )
    if not failures:
        return _stamp_no_manifest_warning(metadata)
    _refuse(conn, write_txn, task_id, verb, failures, manifest=False, since=since)


# --- run window ------------------------------------------------------------

def _run_claimed_from_review(conn, task_id: str, row) -> bool:
    """True when the card's current run was claimed out of ``review``.

    ``claim_review_task`` flips ``review -> running`` before the reviewer
    does anything, so the live status can no longer identify a reviewer —
    the dispatched reviewer approving a bare/ruling card was refused by the
    live-status check (review round 2, F3). The run's ``claimed`` event still
    carries ``source_status: "review"``; same predicate as kanban_db's
    ``_retry_status_for_run``. Scoped to the current run, so the exemption
    cannot leak to the implementer's next run after a request_changes cycle.
    """
    if row["current_run_id"] is None:
        return False
    from hermes_cli.kanban_db import _json_dict, _latest_event  # lazy, as above

    event = _latest_event(conn, task_id, "claimed", row["current_run_id"])
    payload = _json_dict(event["payload"]) if event is not None else {}
    return payload.get("source_status") == "review"


def _run_window_start(conn, task_id: str, row) -> int:
    """Start of the card's latest run; falls back to claim/creation time when
    no run row exists (manual CLI transitions on never-claimed cards)."""
    started = conn.execute(
        "SELECT COALESCE(("
        "  SELECT started_at FROM task_runs WHERE id = ?),"
        " (SELECT started_at FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1),"
        " ?, ?) AS s",
        (row["current_run_id"], task_id, row["started_at"], row["created_at"]),
    ).fetchone()["s"]
    return int(started if started is not None else row["created_at"])


# --- text scan (fence-aware) --------------------------------------------------

def _fence_walk(text: str) -> Iterable[tuple[Optional[str], bool]]:
    """Yield ``(line, in_fence)`` over *text*; a fence marker line is yielded
    as ``(None, in_fence_after_marker)`` so both readers can see fence
    boundaries (block content must end when its fence closes). One walker for
    both fence-aware readers below so sentinel and manifest can't drift on
    what "inside a fence" means."""
    in_fence = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            yield None, in_fence
            continue
        yield line, in_fence


def _has_standalone_sentinel(text: Optional[str]) -> bool:
    """True when a line is exactly ``deliverable: none``, outside code fences.
    Prose mentions, inline code, and fenced examples do NOT count: cards quote
    this rule (including this gate's own refusal text) and quoting must never
    open the escape hatch (review round 2, F1)."""
    if not text:
        return False
    return any(line is not None and not fenced and _SENTINEL_RE.match(line)
               for line, fenced in _fence_walk(text))


# --- manifest ---------------------------------------------------------------

def _parse_manifest(texts: Iterable[str]) -> Optional[list[tuple[str, str]]]:
    """Union of declared ``deliverables:`` blocks across card body and comments.

    A block binds ONLY when its head line sits inside a fenced block — the
    design note says "declare deliverables in the body as a fenced block", and
    cards quote the design's example block as prose (review round 2, F2).
    None = no manifest on the card (floor applies). A bound block runs from
    its head line while indented ``commit:``/``attach:`` entries follow; the
    fence closing or any other non-blank line ends it. A head with no entries
    is not a contract yet: fall back to the floor.
    """
    entries: list[tuple[str, str]] = []
    for text in texts:
        if not text or "deliverable" not in text.lower():
            continue
        in_block = False
        for line, in_fence in _fence_walk(text):
            if line is None:
                in_block = False  # fence boundary closes any open block
                continue
            if _MANIFEST_HEAD_RE.match(line):
                in_block = in_fence  # outside a fence it's prose, not a contract
                continue
            if not in_block:
                continue
            if not line.strip():
                continue
            entry = _MANIFEST_ENTRY_RE.match(line)
            if entry:
                kind = entry.group(1).lower()
                pair = (kind, entry.group(2))
                if pair not in entries:
                    entries.append(pair)
            else:
                in_block = False
    return entries or None


def _verify_manifest(conn, task_id: str, manifest, workspace_path, since: int,
                     metadata: Optional[dict] = None) -> list[str]:
    """One failure string per manifest entry that cannot be verified."""
    commit_paths = _commit_paths_since(workspace_path, since)
    attached = [
        r["filename"] for r in conn.execute(
            "SELECT filename FROM task_attachments WHERE task_id = ?", (task_id,)).fetchall()
    ]
    from hermes_cli.kanban_db import _cleaned_artifact_paths  # lazy, as above
    declared_names = [os.path.basename(p) for p in _cleaned_artifact_paths(metadata)
                      if os.path.isfile(p)]
    failures: list[str] = []
    for kind, value in manifest:
        label = f"{kind}:{value}"
        if kind == "attach":
            # An attachment row, or an existing file declared in this very
            # call's metadata["artifacts"] (staged on commit, F4 ordering).
            if not any(_attachment_matches(name, value) for name in attached + declared_names):
                failures.append(f"{label} — no attachment named {value} on this card")
            continue
        if commit_paths is None:
            failures.append(f"{label} — card workspace has no git repo to check")
        elif not _path_in_commits(commit_paths, value):
            failures.append(f"{label} — no commit touching {value} since the run started")
    return failures


def _attachment_matches(stored: str, declared: str) -> bool:
    """Exact name, or the kernel's collision rename ``<stem>_<N><.ext>``."""
    if stored == declared:
        return True
    stem, ext = os.path.splitext(declared)
    return re.fullmatch(re.escape(stem) + r"_\d+" + re.escape(ext), stored) is not None


def _path_in_commits(commit_paths: set[str], declared: str) -> bool:
    declared = declared.strip().lstrip("./")
    for path in commit_paths:
        if path == declared or path.endswith("/" + declared) or declared.endswith("/" + path):
            return True
    return False


# --- floor ------------------------------------------------------------------

def _floor_failures(
    conn, task_id: str, row, since: int, comment_bodies: list[str], *,
    prose: Iterable[Optional[str]], metadata: Optional[dict],
    verified_cards: Optional[Iterable[str]],
) -> list[str]:
    """The floor is the OR of its signals: any one product clears it.
    Returns [] on pass, else the full missing-signals list for the refusal.
    Cheap signals first; the git probe only runs when nothing cheaper passed."""
    if _has_standalone_sentinel(row["body"]) or any(
            _has_standalone_sentinel(c) for c in comment_bodies):
        return []
    if verified_cards is not None and list(verified_cards):
        return []
    if conn.execute(
        "SELECT 1 FROM task_attachments WHERE task_id = ? AND created_at >= ? LIMIT 1",
        (task_id, since),
    ).fetchone() is not None:
        return []
    if _declared_artifact_declared(metadata):
        return []
    pr_texts = [p for p in prose if p]
    if row["result"]:
        pr_texts.append(row["result"])
    pr_texts.extend(_metadata_strings(metadata))
    if any(_PR_URL_RE.search(t) for t in pr_texts) or any(
            _PR_URL_RE.search(c) for c in comment_bodies):
        return []
    if bool(verified_cards) or conn.execute(
        "SELECT 1 FROM task_events WHERE kind = 'created' AND created_at >= ? AND "
        "(payload LIKE ? OR payload LIKE ?) LIMIT 1",
        (since, f'%"creator_task_id": "{task_id}"%', f'%"creator_task_id":"{task_id}"%'),
    ).fetchone() is not None:
        return []
    if _commit_paths_since(row["workspace_path"], since):
        return []
    return [
        "no task attachment added since the run started",
        "no new commits in the workspace repo",
        "no PR URL in comments/summary/metadata",
        "no cards created this run",
        "no standalone `deliverable: none` line in card body/comments",
    ]


def _declared_artifact_declared(metadata: Optional[dict]) -> bool:
    """True when the transition declares artifacts that exist on disk.

    ``metadata["artifacts"]`` paths are staged into ``task_attachments`` INSIDE
    the completion txn — i.e. after this gate has run. The kernel's own primary
    deliverable path therefore reads as "declared here, attached on commit":
    at least one declared path existing is the signal (none existing = nothing
    durable = the floor still fails). (self-found, review round 2, F4)
    """
    from hermes_cli.kanban_db import _cleaned_artifact_paths  # lazy, as above

    return any(os.path.isfile(p) for p in _cleaned_artifact_paths(metadata)[:50])


def _metadata_strings(metadata: Any) -> list[str]:
    """String values of a metadata structure (bounded depth) for PR-URL scan."""
    out: list[str] = []

    def walk(node: Any, depth: int) -> None:
        if depth > 3 or len(out) >= 50:
            return
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value, depth + 1)

    walk(metadata, 0)
    return out


# --- workspace git probe ------------------------------------------------------

def _commit_paths_since(workspace_path: Optional[str], since: int) -> Optional[set[str]]:
    """Paths touched by commits whose committer time >= ``since``; None when the
    workspace is missing or not a git repo. Fail-soft: any git trouble reads as
    no repo (other floor signals still pass the card)."""
    if not workspace_path or not os.path.isdir(workspace_path):
        return None
    show = _run_git(workspace_path, "rev-parse", "--show-toplevel")
    if show is None or not show.strip():
        return None
    log = _run_git(
        workspace_path, "log", "-n", str(_GIT_LOG_LIMIT), "--name-only",
        "--pretty=format:__C__%ct",
    )
    if log is None:
        return None
    paths: set[str] = set()
    for chunk in log.split("__C__"):
        lines = chunk.splitlines()
        if not lines:
            continue
        try:
            when = int(lines[0].strip())
        except ValueError:
            continue
        if when < since:
            continue
        paths.update(line.strip().lstrip("./") for line in lines[1:] if line.strip())
    return paths


def _run_git(cwd: str, *args: str) -> Optional[str]:
    try:
        done = subprocess.run(
            ("git", "-C", cwd, *args), capture_output=True, text=True, encoding="utf-8",
            timeout=_GIT_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _log.debug("deliverable gate git probe failed (%s): %s", args[0], exc)
        return None
    return done.stdout if done.returncode == 0 else None


# --- refusal / warning ---------------------------------------------------------

def _stamp_no_manifest_warning(metadata: Optional[dict]) -> Optional[dict]:
    if metadata is None:
        return {NO_MANIFEST_WARNING_KEY: NO_MANIFEST_WARNING}
    if isinstance(metadata, dict):
        metadata[NO_MANIFEST_WARNING_KEY] = NO_MANIFEST_WARNING
    return metadata


def _refuse(conn, write_txn, task_id: str, verb: str, failures: list[str], *,
            manifest: bool, since: int) -> None:
    """Record the auditable refusal event, then raise. No task state touched."""
    from hermes_cli.kanban_db import _append_event

    with write_txn(conn):
        _append_event(conn, task_id, _EVENT_KINDS[verb], {
            "reason": "manifest" if manifest else "floor",
            "missing": failures[:10],
            "run_window_start": since,
        })
    raise NoDeliverableError(task_id, verb=verb, failures=failures, manifest=manifest)
