"""Feature-completion changelog prompt (card t_5491f1b5).

When the last open card of a feature reaches ``done``, ``complete_task``
files one changelog-entry card for the changelog seat, carrying the feature
slug, every card of the group, and each card's PR URL + merge commit. The
policy section lives in the base-home config; tests redirect
``reviewer_roles.base_home_config_path`` (the seam ``changelog_prompt``
resolves late-bound) at a tmp file, so nothing reads a real
``~/.hermes/config.yaml``. The fixture model follows
``test_deployer_seat_chain.py``.
"""
from __future__ import annotations

import json

import pytest

import hermes_cli.kanban_db as kb
import hermes_cli.reviewer_roles as rr
from hermes_cli.kanban_db import changelog_prompt as cp
from hermes_cli.kanban_db.changelog_prompt import _normalize_settings, _pr_citations
from hermes_cli.kanban_db_connect import connect as kbc_connect

PR_A = "https://github.com/elight/hermes-agent/pull/901"
PR_B = "https://github.com/elight/hermes-agent/pull/902"
SHA_A = "a" * 40
SHA_B = "b" * 40
CREATOR = "changelog-orchestrator"

PROMPT_YAML = """\
kanban:
  changelog_prompt:
    assignee: principal-engineer
"""


@pytest.fixture()
def conn(tmp_path):
    c = kbc_connect(tmp_path / "kanban.db")
    yield c
    c.close()


@pytest.fixture()
def seat_on(tmp_path, monkeypatch):
    """Activate the changelog prompt (seat principal-engineer; no reviewer_roles
    section, so the decider-seat hand-off stays off)."""
    path = tmp_path / "base-config.yaml"
    path.write_text(PROMPT_YAML, encoding="utf-8")
    monkeypatch.setattr(rr, "base_home_config_path", lambda: path)
    yield path


@pytest.fixture()
def seat_off(monkeypatch, tmp_path):
    """Guarantee the feature is inactive even if the developer's real base-home
    config happens to carry a changelog_prompt section."""
    monkeypatch.setattr(rr, "base_home_config_path", lambda: tmp_path / "absent.yaml")


@pytest.fixture(autouse=True)
def _default_ship_probes(monkeypatch):
    """The ship gate's external reads are seams (card t_ccd8539c): no test ever
    calls ``gh`` or ``git``. Default polarity keeps the pre-gate fixtures firing
    — every recorded PR reads as GitHub-MERGED, every recorded sha as an
    ancestor of the ship branch, nothing below the changelog coverage floor.
    ``raising=False`` so this fixture also lands on pre-fix bytes: the RED run
    then fails on behaviour (a card gets filed), not on a missing attribute."""
    monkeypatch.setattr(
        cp, "_fetch_pr_ship",
        lambda url: {"state": "MERGED", "merged_at": "2026-12-15T12:00:00Z", "merge_commit": None},
        raising=False,
    )
    monkeypatch.setattr(cp, "_sha_is_ancestor", lambda sha: True, raising=False)
    monkeypatch.setattr(cp, "_below_coverage_floor", lambda sha, merged_at: False, raising=False)


def _feature_card(conn, title, feature=None):
    tid = kb.create_task(conn, title=title, assignee="builder", feature=feature)
    kb.add_comment(conn, tid, "builder", "deliverable: none")
    return tid


def _implement_and_complete(conn, tid, *, pr=PR_A, merge=SHA_A):
    """builder claims -> completes with PR evidence."""
    run = kb.claim_task(conn, tid, claimer="builder:1")
    assert run is not None
    metadata = {} if pr is None else {"published_pr": pr, "merge_commit": merge}
    assert kb.complete_task(
        conn, tid, summary=f"shipped ({pr})", metadata=metadata,
        expected_run_id=run.current_run_id,
    ) is True
    return tid


def _approve_review_lane(conn, tid, *, pr, merge):
    """builder claims + requests review; the seat approves from ``review``."""
    run = kb.claim_task(conn, tid, claimer="builder:1")
    assert kb.request_review(
        conn, tid, summary="implemented + verified", reviewer="principal-engineer",
        expected_run_id=run.current_run_id,
    ) is True
    review = kb.claim_review_task(conn, tid, claimer="principal-engineer:1", ttl_seconds=300)
    assert review is not None
    assert kb.complete_task(
        conn, tid, summary=f"approved ({pr})",
        metadata={"published_pr": pr, "merge_commit": merge},
        expected_run_id=review.current_run_id,
    ) is True


def _prompt_cards(conn):
    # rowid breaks created_at ties: two features closing within the same
    # second is the exact race this seam serialises (card t_ad761505).
    return conn.execute(
        "SELECT id, title, body, assignee, status, feature, idempotency_key "
        "FROM tasks WHERE created_by = ? ORDER BY created_at, rowid", (CREATOR,),
    ).fetchall()


def _parent_ids(conn, tid):
    return kb.parent_ids(conn, tid)


def _event_kinds(conn, tid):
    return [e.kind for e in kb.list_events(conn, tid)]


def _event_payload(conn, tid, kind):
    for event in reversed(kb.list_events(conn, tid)):
        if event.kind == kind:
            p = event.payload
            return json.loads(p) if isinstance(p, str) else (p or {})
    return None


# ------------------------------------------------------------------ gating


def test_no_config_section_keeps_old_behaviour(conn, seat_off):
    _implement_and_complete(conn, _feature_card(conn, "Feature work", "changelog"))
    assert _prompt_cards(conn) == []


def test_no_pr_recorded_prompts_nothing(conn, seat_on):
    """A finished feature nobody shipped as code (RCA/docs-style) earns no
    changelog entry: the prompt payload is PR-shaped, no PR means nothing to
    put in the changelog."""
    _implement_and_complete(
        conn, _feature_card(conn, "Investigate flake", "ops-notes"), pr=None,
    )
    assert _prompt_cards(conn) == []


def test_sibling_still_open_blocks_until_it_closes(conn, seat_on):
    a = _feature_card(conn, "Parser branch", "billing")
    kb.create_task(conn, title="Exporter branch", assignee="builder", feature="billing")
    _implement_and_complete(conn, a, pr=PR_A, merge=SHA_A)
    assert _prompt_cards(conn) == []
    assert "changelog_prompt_fired" not in _event_kinds(conn, a)


# ---------------------------------------------------------------- firing


def test_single_card_feature_fires_seat_card(conn, seat_on):
    tid = _implement_and_complete(conn, _feature_card(conn, "Feature work", "changelog"))
    prompts = _prompt_cards(conn)
    assert len(prompts) == 1
    card = prompts[0]
    assert card["assignee"] == "principal-engineer"
    assert card["status"] == "ready"
    assert card["feature"] is None  # never joins a build group (no recursion)
    assert card["idempotency_key"] == "changelog:changelog:1"
    body = card["body"]
    for fact in (tid, "Feature work", PR_A, SHA_A, "CHANGELOG-elight.md"):
        assert fact in body
    payload = _event_payload(conn, tid, "changelog_prompt_fired")
    assert payload is not None and payload["prompt_card"] == card["id"]
    assert payload["members"] == [tid] and payload["key"] == "changelog:changelog:1"


def test_untagged_card_is_a_feature_of_one(conn, seat_on):
    tid = _implement_and_complete(conn, _feature_card(conn, "Fix the flake"))
    prompts = _prompt_cards(conn)
    assert len(prompts) == 1
    assert prompts[0]["idempotency_key"] == f"changelog:{tid}:1"
    assert f"single-card feature {tid}" in prompts[0]["body"]


def test_two_branch_feature_fires_only_after_the_last(conn, seat_on):
    """Branch A done first keeps the feature open (a sibling is not
    done/archived); branch B closing through the review lane closes the
    group and fires exactly one prompt naming both cards and both PRs."""
    a = _feature_card(conn, "Parser branch", "billing")
    b = _feature_card(conn, "Exporter branch", "billing")
    _implement_and_complete(conn, a, pr=PR_A, merge=SHA_A)
    _approve_review_lane(conn, b, pr=PR_B, merge=SHA_B)
    prompts = _prompt_cards(conn)
    assert len(prompts) == 1
    assert prompts[0]["idempotency_key"] == "changelog:billing:2"
    body = prompts[0]["body"]
    for fact in (a, b, "Parser branch", "Exporter branch", PR_A, PR_B, SHA_A, SHA_B):
        assert fact in body
    assert "changelog_prompt_fired" not in _event_kinds(conn, a)
    assert "changelog_prompt_fired" in _event_kinds(conn, b)


def test_archived_sibling_counts_closed(conn, seat_on):
    kb.create_task(conn, title="Dropped sub-feature", assignee="builder", feature="retired")
    dropped = conn.execute("SELECT id FROM tasks WHERE title = 'Dropped sub-feature'").fetchone()["id"]
    assert kb.archive_task(conn, dropped) is True
    _implement_and_complete(conn, _feature_card(conn, "What shipped", "retired"))
    prompts = _prompt_cards(conn)
    assert len(prompts) == 1
    assert prompts[0]["idempotency_key"] == "changelog:retired:2"


# -------------------------------------------------- once-per-completion


def test_reopened_card_does_not_double_fire(conn, seat_on):
    """Reopen + re-complete recomputes the same ``feature+version`` key; the
    existing non-archived prompt card is reused, never duplicated."""
    tid = _implement_and_complete(conn, _feature_card(conn, "Feature work", "changelog"))
    first = _prompt_cards(conn)[0]["id"]
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
    rerun = kb.claim_task(conn, tid, claimer="builder:2")
    assert kb.complete_task(
        conn, tid, summary=f"re-shipped ({PR_A})",
        metadata={"published_pr": PR_A, "merge_commit": SHA_A},
        expected_run_id=rerun.current_run_id,
    ) is True
    prompts = _prompt_cards(conn)
    assert [row["id"] for row in prompts] == [first]
    assert "changelog_prompt_skipped" in _event_kinds(conn, tid)


def test_extended_feature_asks_again_next_generation(conn, seat_on):
    """A card later added to the feature raises the generation on its next
    closure — that is a NEW feature completion and earns its own entry ask."""
    a = _feature_card(conn, "Parser branch", "billing")
    b = _feature_card(conn, "Exporter branch", "billing")
    _implement_and_complete(conn, a, pr=PR_A, merge=SHA_A)
    _approve_review_lane(conn, b, pr=PR_B, merge=SHA_B)
    assert [row["idempotency_key"] for row in _prompt_cards(conn)] == ["changelog:billing:2"]
    _implement_and_complete(
        conn, _feature_card(conn, "Follow-up hardening", "billing"),
        pr="https://github.com/elight/hermes-agent/pull/903", merge="c" * 40,
    )
    assert [row["idempotency_key"] for row in _prompt_cards(conn)] == [
        "changelog:billing:2", "changelog:billing:3",
    ]


def test_prompt_card_completion_never_reprompts(conn, seat_on):
    """Levi's changelog card closing (with its own changelog PR) is not a
    feature completion: the recursion guard names the prompt creator."""
    tid = _implement_and_complete(conn, _feature_card(conn, "Feature work", "changelog"))
    pid = _prompt_cards(conn)[0]["id"]
    run = kb.claim_task(conn, pid, claimer="principal-engineer:1")
    assert kb.complete_task(
        conn, pid,
        summary="changelog entry committed (https://github.com/elight/hermes-agent/pull/909)",
        metadata={"published_pr": "https://github.com/elight/hermes-agent/pull/909"},
        expected_run_id=run.current_run_id,
    ) is True
    assert [row["id"] for row in _prompt_cards(conn)] == [pid]
    assert not any(
        k.startswith("changelog_prompt_") for k in _event_kinds(conn, pid)
    )
    assert _event_kinds(conn, tid).count("changelog_prompt_fired") == 1


# ------------------------------------------------------- lane serialisation
#
# Two changelog cards open at once race on one deliverable file
# (CHANGELOG-elight.md): both PRs off main collide add/add. The seam now
# gates every new prompt card behind the prompt cards still open when it is
# filed (oldest-first order), so the lane ships one entry at a time and the
# queue releases itself as cards close (card t_ad761505).


def test_lone_prompt_card_gets_no_parent(conn, seat_on):
    """Control: with no sibling prompt card open, nothing is gated — the
    single-entry case keeps filing straight into ``ready``."""
    _implement_and_complete(conn, _feature_card(conn, "Feature work", "changelog"))
    prompts = _prompt_cards(conn)
    assert len(prompts) == 1
    assert _parent_ids(conn, prompts[0]["id"]) == []
    assert prompts[0]["status"] == "ready"


def test_second_feature_serialises_behind_the_open_prompt_card(conn, seat_on):
    """The measured race: two features close near each other, so the second
    changelog card waits on the first instead of racing it for the same file."""
    _implement_and_complete(conn, _feature_card(conn, "First feature", "alpha"), pr=PR_A, merge=SHA_A)
    _implement_and_complete(conn, _feature_card(conn, "Second feature", "beta"), pr=PR_B, merge=SHA_B)
    prompts = _prompt_cards(conn)
    assert [row["idempotency_key"] for row in prompts] == [
        "changelog:alpha:1", "changelog:beta:1",
    ]
    first, second = prompts
    assert first["status"] == "ready"
    assert _parent_ids(conn, first["id"]) == []
    assert second["status"] != "ready"
    assert second["status"] == "todo"
    assert _parent_ids(conn, second["id"]) == [first["id"]]


def test_third_prompt_card_waits_for_every_older_open_card(conn, seat_on):
    """Batch closures (the PE measured six in ~2h): gating only the single
    oldest open card would promote cards #2 and #3 together when #1 closes —
    the same race, one link later. Each new card waits on ALL older open
    prompt cards, so the lane is strictly serial."""
    _implement_and_complete(conn, _feature_card(conn, "First feature", "alpha"), pr=PR_A, merge=SHA_A)
    _implement_and_complete(conn, _feature_card(conn, "Second feature", "beta"), pr=PR_B, merge=SHA_B)
    _implement_and_complete(
        conn, _feature_card(conn, "Third feature", "gamma"),
        pr="https://github.com/elight/hermes-agent/pull/903", merge="c" * 40,
    )
    first, second, third = _prompt_cards(conn)
    assert _parent_ids(conn, second["id"]) == [first["id"]]
    assert set(_parent_ids(conn, third["id"])) == {first["id"], second["id"]}
    assert second["status"] == "todo"
    assert third["status"] == "todo"


def test_closing_the_lead_card_promotes_the_next(conn, seat_on):
    """The queue releases itself: the seat closes the lead entry and the next
    card promotes to ``ready`` with no human step."""
    _implement_and_complete(conn, _feature_card(conn, "First feature", "alpha"), pr=PR_A, merge=SHA_A)
    _implement_and_complete(conn, _feature_card(conn, "Second feature", "beta"), pr=PR_B, merge=SHA_B)
    first, second = _prompt_cards(conn)
    assert second["status"] == "todo"
    run = kb.claim_task(conn, first["id"], claimer="principal-engineer:1")
    assert kb.complete_task(
        conn, first["id"], summary="entry committed",
        metadata={"published_pr": "https://github.com/elight/hermes-agent/pull/909"},
        expected_run_id=run.current_run_id,
    ) is True
    statuses = {row["id"]: row["status"] for row in _prompt_cards(conn)}
    assert statuses[first["id"]] == "done"
    assert statuses[second["id"]] == "ready"
    # Recursion guard holds even while the lane promotes: no third card.
    assert len(_prompt_cards(conn)) == 2


# ------------------------------------------------------- coverage dedup (t_087f5bd9)
#
# One shipped PR often closes through several cards (review, deploy/merge,
# verdict mirror). Measured 2026-12-14: reconciler PR #81 closed through
# three cards and the seam fired THREE changelog cards; only the first
# carried content, the seat closed the rest with no-entry rulings. Now the
# PR citations a card carries (body/comments/run metadata) are its coverage
# key: an overlap with an existing non-archived changelog card annotates
# that card instead of minting a duplicate entry ask.

RECON_URL = "https://github.com/elight/hermes-reconciler/pull/81"
RECON_CITE = "elight/hermes-reconciler#81"


def _ship_card(conn, title, *, cite=RECON_CITE, url=RECON_URL, feature=None):
    """Close a card the way a shipped PR is actually recorded: the full pull
    URL in the completion metadata, the ``owner/repo#n`` shorthand cited in
    a comment (house convention posts the URL as a comment too)."""
    tid = _feature_card(conn, title, feature)
    kb.add_comment(conn, tid, "builder", f"shipped via {cite} ({url})")
    _implement_and_complete(conn, tid, pr=url, merge=SHA_A)
    return tid


def _coverage_notes(conn, pid):
    return [
        row["body"] for row in conn.execute(
            "SELECT body FROM task_comments WHERE task_id = ? AND author = ? ORDER BY id",
            (pid, CREATOR),
        )
    ]


def test_three_closers_of_one_shipped_pr_fire_one_card(conn, seat_on):
    """The measured incident: three closers citing elight/hermes-reconciler#81
    -> exactly ONE changelog card; closers 2 and 3 comment on it instead."""
    first = _ship_card(conn, "Review: Matrix sender fence")
    prompts = _prompt_cards(conn)
    assert len(prompts) == 1
    pid = prompts[0]["id"]
    assert "changelog_prompt_fired" in _event_kinds(conn, first)
    assert "changelog_prompt_covered" not in _event_kinds(conn, first)

    second = _ship_card(conn, "Deploy/merge: Matrix sender fence")
    third = _ship_card(conn, "Verdict mirror: Matrix sender fence")

    # One shipped PR -> one changelog card, still exactly the first one.
    assert [row["id"] for row in _prompt_cards(conn)] == [pid]
    notes = _coverage_notes(conn, pid)
    assert len(notes) == 2
    for note, tid in zip(notes, (second, third)):
        assert tid in note
        assert RECON_CITE in note            # names the PR that overlaps
        assert "also rides" in note
        assert "seat decides if it adds anything" in note
        payload = _event_payload(conn, tid, "changelog_prompt_covered")
        assert payload is not None
        assert payload["covered_by"] == pid
        assert payload["overlap"] == [RECON_CITE]

    # Reopen + re-complete the covered card: the note guard holds, no stack.
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (second,))
    rerun = kb.claim_task(conn, second, claimer="builder:2")
    assert rerun is not None
    assert kb.complete_task(
        conn, second, summary="re-shipped", metadata={"published_pr": RECON_URL,
        "merge_commit": SHA_A}, expected_run_id=rerun.current_run_id,
    ) is True
    assert [row["id"] for row in _prompt_cards(conn)] == [pid]
    assert len(_coverage_notes(conn, pid)) == 2


def test_done_covering_card_still_absorbs_later_members(conn, seat_on):
    """The rule is non-archived, ANY status: the seat already shipped the
    entry and closed its card — a later member of the same PR comments on
    that done card instead of opening one the seat would only close."""
    _ship_card(conn, "Review: Matrix sender fence")
    pid = _prompt_cards(conn)[0]["id"]
    run = kb.claim_task(conn, pid, claimer="principal-engineer:1")
    assert run is not None
    assert kb.complete_task(
        conn, pid, summary="entry committed",
        metadata={"published_pr": "https://github.com/elight/hermes-agent/pull/909"},
        expected_run_id=run.current_run_id,
    ) is True
    _ship_card(conn, "Deploy/merge: Matrix sender fence")
    assert [row["id"] for row in _prompt_cards(conn)] == [pid]
    notes = _coverage_notes(conn, pid)
    assert len(notes) == 1 and "also rides" in notes[0]


def test_archived_covering_card_does_not_absorb(conn, seat_on):
    """Archived means the board threw the entry ask away — coverage does not
    survive archiving, so the same PR's next closure files a fresh card."""
    _ship_card(conn, "Review: Matrix sender fence")
    pid = _prompt_cards(conn)[0]["id"]
    assert kb.archive_task(conn, pid) is True
    _ship_card(conn, "Deploy/merge: Matrix sender fence")
    live = [row for row in _prompt_cards(conn) if row["status"] != "archived"]
    assert len(live) == 1
    assert live[0]["id"] != pid


def test_closer_citing_no_covered_pr_still_fires(conn, seat_on):
    """Rule 3: only ALREADY-covered content is suppressed. A card whose PR
    nobody has covered — no citation comment of its own, the pull URL lives
    only in the published_pr metadata — still files its own entry ask, so
    single-changelog-card features keep working."""
    _ship_card(conn, "Review: Matrix sender fence")  # covers reconciler#81
    other = _feature_card(conn, "Fix the flake")     # cites nothing itself
    _implement_and_complete(conn, other, pr=PR_B, merge=SHA_B)
    prompts = _prompt_cards(conn)
    assert len(prompts) == 2
    assert f"single-card feature {other}" in prompts[1]["body"]
    assert "changelog_prompt_fired" in _event_kinds(conn, other)
    assert "changelog_prompt_covered" not in _event_kinds(conn, other)


def test_citations_normalise_shorthand_and_url(conn):
    """Coverage keys fold case and spelling: ``Elight/Hermes-Reconciler#81``
    and the pull URL are ONE key; a bare ``#12``, a version, and a
    zero-padded ``x/y#007`` are not PR citations."""
    tid = kb.create_task(
        conn, title="Cites", assignee="b",
        body="Rides Elight/Hermes-Reconciler#81 and "
             "https://github.com/elight/hermes-reconciler/pull/81/files; "
             "not #12, not v1.0.0, not x/y#007",
    )
    assert _pr_citations(conn, tid) == {"elight/hermes-reconciler#81"}
# --------------------------------------------------------------- ship gate
#
# A feature whose members shipped nothing merged owes no changelog entry
# (card t_ccd8539c): card t_41f8b29b fired for PR elight/hermes-agent#385,
# which GitHub reports CLOSED with mergedAt null, and the seat burned a whole
# lane cycle on a "no entry" verdict. Before filing, _fire requires >=1 shipped
# changeset — a GitHub-MERGED published_pr (cross-repo allowed) or a recorded
# merge sha that is an ancestor of the ship branch — and nothing counts if
# every merged change sits below the changelog coverage floor (already inside
# a cut elight-stable-* tag, or merged before CHANGELOG-elight.md existed;
# PE note from t_9afd6461). A zero-ship feature files NO card and NO mesh
# edge; it books one `changelog_prompt_skipped` event carrying `reason`.


def test_merged_published_pr_still_fires(conn, seat_on, monkeypatch):
    """Gate's green side: GitHub reports the member's published_pr MERGED with
    a non-null mergedAt -> the changelog card is filed exactly as before."""
    monkeypatch.setattr(
        cp, "_fetch_pr_ship",
        lambda url: {"state": "MERGED", "merged_at": "2026-12-15T17:00:00Z", "merge_commit": SHA_A},
    )
    tid = _implement_and_complete(conn, _feature_card(conn, "Feature work", "shipgate"))
    prompts = _prompt_cards(conn)
    assert len(prompts) == 1
    assert prompts[0]["idempotency_key"] == "changelog:shipgate:1"
    assert "changelog_prompt_skipped" not in _event_kinds(conn, tid)


def test_closed_unmerged_and_verdict_only_skips(conn, seat_on, monkeypatch):
    """The proof case (t_41f8b29b / PR #385): the feature's only PR is CLOSED
    with mergedAt null and its head is not an ancestor of main; the sibling
    member is a verdict-only card with no PR at all. No card, no mesh edge,
    one audit event naming the failed check."""
    monkeypatch.setattr(cp, "_fetch_pr_ship", lambda url: {
        "state": "CLOSED", "merged_at": None, "merge_commit": None,
    })
    monkeypatch.setattr(cp, "_sha_is_ancestor", lambda sha: False)
    reviewed = _feature_card(conn, "Roster latency fix (review)", "roster-fix")
    _approve_review_lane(conn, reviewed, pr=PR_A, merge=None)
    verdict = _feature_card(conn, "Verdict: no entry owed", "roster-fix")
    run = kb.claim_task(conn, verdict, claimer="builder:1")
    assert run is not None
    assert kb.complete_task(
        conn, verdict, summary="verdict recorded on the review card; no entry owed",
        metadata={}, expected_run_id=run.current_run_id,
    ) is True
    assert _prompt_cards(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM task_links").fetchone()[0] == 0
    kinds = _event_kinds(conn, verdict)
    assert kinds.count("changelog_prompt_skipped") == 1
    assert "changelog_prompt_fired" not in kinds
    payload = _event_payload(conn, verdict, "changelog_prompt_skipped")
    assert payload is not None
    assert payload["key"] == "changelog:roster-fix:2"
    assert payload["members"] == [reviewed, verdict]
    reason = payload["reason"]
    assert isinstance(reason, str) and reason and "\n" not in reason
    assert reason.startswith("no_shipped_changeset")


def test_unreadable_pr_still_fires_via_ancestor_merge_sha(conn, seat_on, monkeypatch):
    """Clause 2 stands alone: GitHub cannot answer for the PR, but a completed
    run records a merge commit that IS an ancestor of the ship branch (the
    autouse stub answers ancestor for SHA_A) -> the feature fired."""
    monkeypatch.setattr(cp, "_fetch_pr_ship", lambda url: None)
    tid = _implement_and_complete(conn, _feature_card(conn, "Ops-scripts ship", "opsx"),
                                  pr=PR_A, merge=SHA_A)
    prompts = _prompt_cards(conn)
    assert len(prompts) == 1
    assert _event_payload(conn, tid, "changelog_prompt_fired") is not None


def test_merged_below_coverage_floor_skips(conn, seat_on, monkeypatch):
    """The t_9afd6461 shape: the merged change sits inside an already-cut
    elight-stable-* release (stub: below floor) -> zero countable ships, so
    the skip event names the coverage floor instead."""
    monkeypatch.setattr(cp, "_below_coverage_floor", lambda sha, merged_at: True)
    tid = _implement_and_complete(conn, _feature_card(conn, "Pre-floor merge", "pre-floor"),
                                  pr=PR_A, merge=SHA_A)
    assert _prompt_cards(conn) == []
    payload = _event_payload(conn, tid, "changelog_prompt_skipped")
    assert payload is not None
    assert payload["key"] == "changelog:pre-floor:1"
    assert payload["members"] == [tid]
    assert payload["reason"].startswith("coverage_floor")


def test_one_ship_above_the_floor_still_fires(conn, seat_on, monkeypatch):
    """Only ZERO countable ships may skip: member A's merge is pre-floor,
    member B's merge is not -> the feature fires."""
    monkeypatch.setattr(cp, "_below_coverage_floor", lambda sha, merged_at: sha == SHA_A)
    a = _feature_card(conn, "Pre-floor merge", "mixed")
    b = _feature_card(conn, "Post-floor merge", "mixed")
    _implement_and_complete(conn, a, pr=PR_A, merge=SHA_A)
    _approve_review_lane(conn, b, pr=PR_B, merge=SHA_B)
    assert [row["idempotency_key"] for row in _prompt_cards(conn)] == ["changelog:mixed:2"]


# ----------------------------------------------------------------- config


def test_assignee_override_is_respected(conn, tmp_path, monkeypatch):
    path = tmp_path / "base-config.yaml"
    path.write_text(
        "kanban:\n  changelog_prompt:\n    assignee: docs-writer\n", encoding="utf-8",
    )
    monkeypatch.setattr(rr, "base_home_config_path", lambda: path)
    _implement_and_complete(conn, _feature_card(conn, "Feature work", "changelog"))
    prompts = _prompt_cards(conn)
    assert [row["assignee"] for row in prompts] == ["docs-writer"]


def test_kill_switch_and_malformed_shapes():
    """Pure policy parsing: absent/enabled:false -> inactive; a non-string
    assignee deactivates instead of filing cards for a garbage profile."""
    assert _normalize_settings({}) is None
    assert _normalize_settings({"kanban": {}}) is None
    assert _normalize_settings({"kanban": {"changelog_prompt": {"enabled": False}}}) is None
    assert _normalize_settings({"kanban": {"changelog_prompt": ["ops"]}}) is None
    assert _normalize_settings({"kanban": {"changelog_prompt": {"assignee": ["ops"]}}}) is None
    assert _normalize_settings({"kanban": {"changelog_prompt": {}}}) == {
        "assignee": "principal-engineer",
    }
