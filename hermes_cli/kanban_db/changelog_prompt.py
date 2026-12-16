"""Feature-completion changelog prompt (card t_5491f1b5).

When the LAST open card of a feature reaches ``done``, the board files one
card for the changelog seat (default ``principal-engineer``) asking for a
single changelog entry covering that feature: feature slug, every card of
the group, and the PR URL + merge commit recorded on each card. Levi writes
``CHANGELOG-elight.md``, commits via a small PR, and bumps the version.
Release tagging stays with Evan + ops (out of this seam).

Grouping (Evan's rules, 2026-12-09): a feature's cards share the ``feature``
tag from card t_50207eb5; a card with NO feature is a feature of one card.
A member counts as closed only at ``done``/``archived``, so a sibling still
in ``review`` (or anywhere else open) keeps the feature — and the prompt —
waiting. No merged PR recorded anywhere in the group means nothing shipped
(RCA/docs-style work), so no changelog entry is asked for.

Fires once per completion: the idempotency key is
``changelog:<feature-slug>:<generation>`` (generation = closed members when
the group closed; the card id stands in for untagged cards). Reopening a
member and re-completing it recomputes the same key, and an existing
non-archived prompt card is reused instead of a second one being filed.
Extending the feature with a new card raises the generation on its next
closure, which asks for the next entry.

The lane is serialised (card t_ad761505): every entry writes the same
``CHANGELOG-elight.md``, so a prompt card filed while older prompt cards are
still open links behind all of them (oldest first, ``created_at``/``rowid``
order). The gated card sits in ``todo`` and promotes on its own as the older
cards close; a refused link is logged, never fatal.

One entry per SHIPPED PR, not per closed card (card t_087f5bd9): a PR that
ships through several cards (review, deploy/merge, verdict mirror — measured
2026-12-14: reconciler PR #81 fired three changelog cards) is ONE shipped
change. The just-closed card's coverage key — every GitHub PR citation
(``owner/repo#<n>`` shorthand or a pull URL, normalised to lower-case
``owner/repo#<number>``) found in its body, comments, and run metadata — is
checked against every non-archived prompt card whose feature's cards carry an
overlapping citation. On an overlap no new card is filed: the covering card
gets one comment naming the new member ("also rides this PR; seat decides if
it adds anything") and the closed card books a ``changelog_prompt_covered``
event. Nothing covered fires exactly as before; the
``changelog:<slug>:<generation>`` key still owns the normal path, and the
overlap check only runs when that key check misses.

Activation follows the ``hermes_cli.reviewer_roles`` seam and contract: the
section lives in the BASE-home ``config.yaml`` (workers are profile-scoped;
the board's policy is owned by the base home). A board without the section —
or with an unparseable one — keeps byte-for-byte old behaviour; a malformed
table must never crash a completion.

    kanban:
      changelog_prompt:
        assignee: principal-engineer   # optional; this is the default
        enabled: true                  # optional kill switch

Package internals are resolved lazily through the facade at call time (this
module is loaded by the package ``__init__``; top-level imports back into the
package would deadlock the cycle — same discipline as ``deployer_seat``).
"""
from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any, Optional

from hermes_cli.kanban_db.microhelpers import _json_dict, _row_get

logger = logging.getLogger(__name__)

DEFAULT_ASSIGNEE = "principal-engineer"
# created_by marker on prompt cards. Doubles as the recursion guard: a card
# filed by this seam must never itself trigger a changelog prompt.
PROMPT_CREATOR = "changelog-orchestrator"
_CLOSED_STATUSES = frozenset({"done", "archived"})
_EVENT_FIRED = "changelog_prompt_fired"
_EVENT_SKIPPED = "changelog_prompt_skipped"
_EVENT_COVERED = "changelog_prompt_covered"


def _normalize_settings(doc: Any) -> Optional[dict]:
    """``kanban.changelog_prompt`` from a parsed config doc; ``None`` when the
    section is absent/disabled/malformed (each problem logged, never raised)."""
    if not isinstance(doc, dict):
        return None
    section = (doc.get("kanban") or {}).get("changelog_prompt") if isinstance(doc.get("kanban"), dict) else None
    if section is None:
        return None
    if not isinstance(section, dict):
        logger.warning("changelog_prompt: section is not a mapping; feature inactive")
        return None
    if section.get("enabled") is False:
        return None
    assignee_raw = section.get("assignee")
    if assignee_raw is not None and not isinstance(assignee_raw, str):
        logger.warning("changelog_prompt: assignee %r is not a string; feature inactive", assignee_raw)
        return None
    assignee = (assignee_raw or "").strip() or DEFAULT_ASSIGNEE
    return {"assignee": assignee}


def load_changelog_prompt_settings() -> Optional[dict]:
    """The live changelog policy, or ``None`` when this board does not run it.

    Fail-soft by contract (same as :mod:`hermes_cli.reviewer_roles`, whose
    base-home config seam it reuses): an unreadable or malformed file
    deactivates the feature instead of raising into ``complete_task``.
    """
    from hermes_cli import reviewer_roles as _rr

    path = _rr.base_home_config_path()
    try:
        from hermes_cli.config_backend import read_config_doc_readonly

        doc = read_config_doc_readonly(path)
    except FileNotFoundError:
        return None
    except Exception as exc:  # health: allow BLE001 -- fail soft is the documented contract
        logger.warning("changelog_prompt: cannot read %s (%s); feature inactive", path, exc)
        return None
    try:
        return _normalize_settings(doc)
    except Exception as exc:  # health: allow BLE001 -- a config read never raises into the board
        logger.warning("changelog_prompt: malformed section in %s (%s); feature inactive", path, exc)
        return None


def _pr_url(meta: dict) -> Optional[str]:
    """Published PR URL from completion metadata (``published_pr`` wins)."""
    from hermes_cli.kanban_pr_acceptance import _PR

    for key in ("published_pr", "pr"):
        value = meta.get(key)
        if isinstance(value, str) and _PR.fullmatch(value.strip()):
            return value.strip()
    return None


def _merge_commit(meta: dict) -> Optional[str]:
    for key in ("merge_commit", "merge_sha"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


# GitHub PR citations (the coverage key, card t_087f5bd9). The URL arm
# catches the full pull link the seat posts as a card comment; the ref arm
# the ``owner/repo#123`` shorthand in prose — its lookbehind stops a longer
# URL's or path's tail from reading as a citation. Owner/repo classes mirror
# ``kanban_pr_acceptance._PR``; both arms normalise to lower-case
# ``owner/repo#<number>`` so the two spellings collide on purpose.
_PR_CITE_URL = re.compile(
    r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)", re.IGNORECASE,
)
_PR_CITE_REF = re.compile(
    r"(?<![\w./-])([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([1-9][0-9]*)", re.IGNORECASE,
)


def _pr_citations(conn: sqlite3.Connection, task_id: str) -> set[str]:
    """Every GitHub PR a card cites, normalised — the card's coverage key.

    Sources (card t_087f5bd9): the card body, every comment, and every run's
    metadata JSON (``published_pr`` lives there). This is the board's own
    record of which shipped PRs a card rode; the same PR spelled as a pull
    URL or as ``owner/repo#<n>`` shorthand yields the same key.
    """
    texts: list[str] = []
    card = conn.execute("SELECT body FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if card is not None:
        texts.append(_row_get(card, "body") or "")
    texts.extend(
        (row["body"] or "") for row in conn.execute(
            "SELECT body FROM task_comments WHERE task_id = ?", (task_id,),
        )
    )
    texts.extend(
        (row["metadata"] or "") for row in conn.execute(
            "SELECT metadata FROM task_runs WHERE task_id = ?", (task_id,),
        )
    )
    cites: set[str] = set()
    for text in texts:
        for pattern in (_PR_CITE_URL, _PR_CITE_REF):
            for match in pattern.finditer(text):
                cites.add(
                    f"{match.group(1).lower()}/{match.group(2).lower()}#{int(match.group(3))}"
                )
    return cites


def _pr_facts(conn: sqlite3.Connection, member_ids: list[str]) -> dict[str, dict]:
    """``{task_id: {pr_url, merge_commit}}`` from each member's completed runs.

    Newest completed run wins per field. This is the board's own record; the
    ``pr-merged`` contract is what proves the merge happened — a run's
    metadata is only where the worker/seat wrote it.
    """
    facts: dict[str, dict[str, Optional[str]]] = {
        tid: {"pr_url": None, "merge_commit": None} for tid in member_ids
    }
    marks = ",".join("?" * len(member_ids))
    rows = conn.execute(
        f"SELECT task_id, metadata FROM task_runs "
        f"WHERE outcome = 'completed' AND task_id IN ({marks}) ORDER BY id DESC",
        tuple(member_ids),
    ).fetchall()
    for row in rows:
        fact = facts[_row_get(row, "task_id")]
        meta = _json_dict(_row_get(row, "metadata"))
        if fact["pr_url"] is None:
            fact["pr_url"] = _pr_url(meta)
        if fact["merge_commit"] is None:
            fact["merge_commit"] = _merge_commit(meta)
    return facts


def _group_members(conn: sqlite3.Connection, card: sqlite3.Row) -> list[sqlite3.Row]:
    """Every card of the completed card's feature; an untagged card is a
    feature of one card (Evan's rule), so its group is just itself."""
    feature = card["feature"]
    if not feature:
        return [card]
    return conn.execute(
        "SELECT id, title, status, tenant FROM tasks WHERE feature = ? ORDER BY created_at",
        (feature,),
    ).fetchall()


def _prompt_body(feature: Optional[str], key: str, members: list[sqlite3.Row],
                 facts: dict[str, dict], *, assignee: str) -> str:
    label = feature or f"single-card feature {members[0]['id']}"
    lines = [
        f"Feature **{label}** is complete: its last open card closed. Write one "
        f"changelog entry for it (you, {assignee}, are the changelog seat).",
        "",
        "## Cards in this feature",
    ]
    for row in members:
        fact = facts[row["id"]]
        pr = fact["pr_url"] or "no PR recorded"
        merge = f" (merge commit `{fact['merge_commit']}`)" if fact["merge_commit"] else ""
        lines.append(f"- `{row['id']}` — {row['title']}: {pr}{merge}")
    lines += [
        "",
        "## The rules (Evan, 2026-12-09)",
        "- Changelog file: `CHANGELOG-elight.md` in elight/hermes-agent.",
        "- Semver: fixes-only feature = patch bump; new feature = minor; breaking = major (not expected).",
        "- Numbering restarts from our current release tag (the repo already has `v1.0.0` and "
        "`elight-stable-1.0.0-beta`); pick the base when writing the first entry.",
        "- Write the entry, commit it to main via a small PR, and bump the version.",
        "- Release (tag the changelog commit, push, `hermes update --no-restart`, restart "
        "gateway/services) is Evan's call to ops — not this card.",
        "",
        f"Idempotency key for this completion: `{key}`.",
    ]
    return "\n".join(lines)


def _older_open_prompt_card_ids(conn: sqlite3.Connection, prompt_id: str) -> list[str]:
    """Prompt cards filed earlier that are still open — the new card's parents.

    Serialisation law (card t_ad761505): the changelog lane has ONE shared
    deliverable (``CHANGELOG-elight.md``), so a new prompt card may not run
    while an older one is open (not ``done``/``archived``; ``review`` counts
    as open until the entry merges). Order is ``created_at`` oldest first,
    ``rowid`` breaking same-second ties — two features closing in the same
    second is exactly the race being closed. When several are open the new
    card waits on ALL of them, not just the oldest: gating the single oldest
    would promote the rest together the moment it closes, which is the same
    race one link later (the PE measured six closures in ~2h).
    """
    anchor = conn.execute(
        "SELECT created_at, rowid AS seq FROM tasks WHERE id = ?", (prompt_id,),
    ).fetchone()
    if anchor is None:
        return []
    rows = conn.execute(
        "SELECT id FROM tasks "
        "WHERE created_by = ? AND status NOT IN ('done', 'archived') AND id != ? "
        "AND (created_at < ? OR (created_at = ? AND rowid < ?)) "
        "ORDER BY created_at, rowid",
        (PROMPT_CREATOR, prompt_id, anchor["created_at"], anchor["created_at"], anchor["seq"]),
    ).fetchall()
    return [row["id"] for row in rows]


def _creator_feature_ids(conn: sqlite3.Connection, creator_id: str) -> list[str]:
    """The cards of the feature group a prompt card was filed for. An
    untagged creator is a feature of one (Evan's rule), matching
    :func:`_group_members`; the group is re-read live, not frozen from the
    prompt body."""
    creator = conn.execute("SELECT feature FROM tasks WHERE id = ?", (creator_id,)).fetchone()
    feature = _row_get(creator, "feature") if creator is not None else None
    if not feature:
        return [creator_id]
    return [
        _row_get(row, "id") for row in conn.execute(
            "SELECT id FROM tasks WHERE feature = ?", (feature,),
        )
    ]


def _covering_prompt_card(
    conn: sqlite3.Connection, task_id: str, citations: set[str],
) -> Optional[tuple[str, set[str]]]:
    """Oldest non-archived changelog card whose feature already cites one of
    ``citations`` — that shipped content is covered, no new card may fire.

    A covering card's coverage is its own citations (its body lists every
    member PR; its completion metadata/comment cite the entry PR it shipped)
    plus the live feature group of the card that triggered it. The
    just-closed card is EXCLUDED from the group scan: a feature EXTENDED
    with a fresh member (the next-generation ask) would otherwise read its
    own brand-new PR back as coverage and never ask for its entry again.
    """
    if not citations:
        return None
    # creator_task_id is not a tasks column: create_task books it in the
    # card's ``created`` event payload (kanban_db/__init__.py), same as the
    # deliverable gate's LIKE probe. Pull both in one query.
    rows = conn.execute(
        "SELECT t.id, "
        "(SELECT e.payload FROM task_events e "
        " WHERE e.task_id = t.id AND e.kind = 'created' ORDER BY e.id LIMIT 1) "
        "AS created_payload "
        "FROM tasks t "
        "WHERE t.created_by = ? AND t.status != 'archived' "
        "ORDER BY t.created_at, t.rowid",
        (PROMPT_CREATOR,),
    ).fetchall()
    for row in rows:
        prompt_id = _row_get(row, "id")
        covered = _pr_citations(conn, prompt_id)
        creator_id = _json_dict(_row_get(row, "created_payload")).get("creator_task_id")
        if not isinstance(creator_id, str):
            creator_id = None
        if creator_id and creator_id != task_id:
            for member_id in _creator_feature_ids(conn, creator_id):
                if member_id != task_id:
                    covered |= _pr_citations(conn, member_id)
        overlap = covered & citations
        if overlap:
            return prompt_id, overlap
    return None


def _coverage_note(card: sqlite3.Row, overlap: set[str]) -> str:
    """The one audit comment the covering card receives (seat decides)."""
    label = _row_get(card, "feature") or "untagged"
    return (
        f"changelog_prompt: card {_row_get(card, 'id')} (feature {label}) also rides "
        f"{', '.join(sorted(overlap))}; seat decides if it adds anything"
    )


def _coverage_note_present(conn: sqlite3.Connection, prompt_id: str, task_id: str) -> bool:
    """True when this member card already annotated the covering card — a
    reopen/re-complete must not stack identical notes."""
    prefix = f"changelog_prompt: card {task_id} "
    for row in conn.execute("SELECT body FROM task_comments WHERE task_id = ?", (prompt_id,)):
        if (_row_get(row, "body") or "").startswith(prefix):
            return True
    return False


def _fire(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    from hermes_cli import kanban_db as _kb

    settings = load_changelog_prompt_settings()
    if settings is None:
        return None
    card = conn.execute(
        "SELECT id, title, feature, status, tenant, created_by FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if card is None or card["created_by"] == PROMPT_CREATOR:
        return None  # unknown card, or this seam's own prompt card closing
    members = _group_members(conn, card)
    if any(row["status"] not in _CLOSED_STATUSES for row in members):
        return None  # feature still open: a sibling card is not done/archived yet
    member_ids = [row["id"] for row in members]
    facts = _pr_facts(conn, member_ids)
    if not any(fact["pr_url"] for fact in facts.values()):
        return None  # nothing shipped: no PR in the group, nothing for the changelog
    slug = card["feature"] or card["id"]
    key = f"changelog:{slug}:{len(members)}"
    # Pre-check only decides WHICH audit event to book; the authoritative
    # dedup lives inside create_task (non-archived key match returns the
    # existing card instead of a duplicate).
    existing = conn.execute(
        "SELECT id FROM tasks WHERE idempotency_key = ? AND status != 'archived' "
        "ORDER BY created_at DESC LIMIT 1",
        (key,),
    ).fetchone()
    if existing is None:
        # One entry per shipped PR, not per closed card (card t_087f5bd9):
        # the key check missed, so this closure looks like a fresh entry ask.
        # If a non-archived prompt card's feature already cites a PR this
        # card rides, the shipped content is covered — annotate that card
        # and file nothing. (Measured 2026-12-14: three cards of reconciler
        # PR #81 closed one after another and minted three entry asks.)
        covered = _covering_prompt_card(conn, task_id, _pr_citations(conn, task_id))
        if covered is not None:
            prompt_id, overlap = covered
            with _kb.write_txn(conn):
                if not _coverage_note_present(conn, prompt_id, task_id):
                    _kb.add_comment(
                        conn, prompt_id, PROMPT_CREATOR, _coverage_note(card, overlap),
                    )
                _kb._append_event(
                    conn, task_id, _EVENT_COVERED,
                    {"feature": card["feature"], "key": key, "covered_by": prompt_id,
                     "overlap": sorted(overlap), "members": member_ids},
                )
            return prompt_id
    prompt_id = _kb.create_task(
        conn,
        title=f"Changelog entry: {slug}",
        body=_prompt_body(card["feature"], key, members, facts, assignee=settings["assignee"]),
        assignee=settings["assignee"],
        created_by=PROMPT_CREATOR,
        tenant=card["tenant"],
        workspace_kind="scratch",
        idempotency_key=key,
        creator_task_id=card["id"],
    )
    with _kb.write_txn(conn):
        _kb._append_event(
            conn, task_id,
            _EVENT_SKIPPED if existing is not None else _EVENT_FIRED,
            {"feature": card["feature"], "key": key, "prompt_card": prompt_id,
             "members": member_ids},
        )
    # Serialise the lane (card t_ad761505): an older prompt card still open
    # means an older entry is still in flight for the same file. link_tasks
    # gates the fresh ``ready`` card back to ``todo``; it promotes on its own
    # when every older card closes. Fail-soft like the rest of this seam: a
    # refused edge (child already running, cycle) is logged, never allowed to
    # disturb the filed card or the committed completion behind it.
    for parent_id in _older_open_prompt_card_ids(conn, prompt_id):
        try:
            _kb.link_tasks(conn, parent_id, prompt_id)
        except Exception as exc:  # health: allow BLE001 -- serialising is best-effort; the filed card stands
            logger.warning(
                "changelog_prompt: could not gate %s behind %s (%s)", prompt_id, parent_id, exc,
            )
    return prompt_id


def maybe_fire_changelog_prompt(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """``complete_task``'s feature-completion hook: file the changelog-entry
    card when this completion closed the last open card of its feature.
    Returns the prompt card id (new or deduped), or ``None`` when nothing
    applied. Fail-soft by contract: a prompt problem never undoes — or
    pretends to undo — a completion that already committed.
    """
    try:
        return _fire(conn, task_id)
    except Exception as exc:  # health: allow BLE001 -- never undo a committed completion
        logger.warning("changelog_prompt: evaluation for %s failed (%s)", task_id, exc)
        return None
