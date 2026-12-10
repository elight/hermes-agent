"""Ship-chain acceptance: the decider seat's ``VERDICT: go`` hands the card to
the deployer seat instead of completing it, and a ``pr-merged`` contract only
completes once GitHub reports the named PR's ``mergedAt`` non-null.

The hand-off lane is gated on the card carrying a PR-shaped contract
(``pr-merged``, ``OWNER/REPO``, or an exact PR URL): a ``local-only`` card
has no PR for ops to merge, so its review completion stays terminal
(t_d182d502).

Fixture model follows ``test_kanban_review_lifecycle_complete.py``. The seat
table itself lives in the base-home config; tests redirect
``reviewer_roles.base_home_config_path`` at a tmp file so nothing here ever
reads or writes a real ``~/.hermes/config.yaml``.
"""
from __future__ import annotations

import json

import pytest

import hermes_cli.kanban_db as kb
import hermes_cli.pr_pipeline as pp
import hermes_cli.reviewer_roles as rr
from hermes_cli.kanban_db_connect import connect as kbc_connect

PR_URL = "https://github.com/elight/hermes-agent/pull/999"

SEAT_YAML = """\
kanban:
  reviewer_roles:
    version: 2
    roles:
      decider:
        profile: principal-engineer
        prompt_file: docs/pipeline-prompts/decider.md
      deployer:
        profile: ops
        prompt_file: docs/pipeline-prompts/deployer.md
"""


@pytest.fixture()
def conn(tmp_path):
    c = kbc_connect(tmp_path / "kanban.db")
    yield c
    c.close()


@pytest.fixture()
def seat(tmp_path, monkeypatch):
    """Activate the seat table (decider=principal-engineer, deployer=ops)."""
    path = tmp_path / "base-config.yaml"
    path.write_text(SEAT_YAML, encoding="utf-8")
    monkeypatch.setattr(rr, "base_home_config_path", lambda: path)
    yield path


@pytest.fixture()
def no_seat(monkeypatch, tmp_path):
    """Guarantee the table is inactive even if the developer's real base home
    config happens to carry one."""
    monkeypatch.setattr(rr, "base_home_config_path", lambda: tmp_path / "absent.yaml")


def _event(events, kind):
    return next((e for e in reversed(events) if getattr(e, "kind", None) == kind), None)


def _payload(ev):
    p = ev.payload
    return json.loads(p) if isinstance(p, str) else (p or {})


def _claimed_review(conn, *, title="Ship the thing", completion_contract="local-only"):
    """builder implements -> review requested -> reviewer claims (running).

    ``completion_contract`` defaults to the production default (a bare card is
    local-only); seat-chain tests must name their PR contract explicitly
    (t_d182d502: only PR-shaped cards may enter the deployer lane)."""
    tid = kb.create_task(conn, title=title, assignee="builder",
                         completion_contract=completion_contract)
    kb.add_comment(conn, tid, "builder", "deliverable: none")
    kb.claim_task(conn, tid, claimer="builder:1")
    task = kb.get_task(conn, tid)
    assert kb.request_review(
        conn, tid, summary="implemented + verified", reviewer="principal-engineer",
        expected_run_id=task.current_run_id,
    ) is True
    claimed = kb.claim_review_task(conn, tid, claimer="principal-engineer:1", ttl_seconds=300)
    assert claimed is not None
    return tid, claimed.current_run_id


# ---------------------------------------------------------------- seat table


def test_seat_profiles_round_trip(seat):
    assert rr.seat_profiles() == ("principal-engineer", "ops")
    ctx = rr.deployer_seat_context()
    assert ctx["profile"] == "ops"


def test_seat_prompt_text_lands_under_the_documented_key(seat):
    """Producer half of the seat-prompt contract: the prompt file's text is
    stored beside ``prompt_file`` under exactly ``prompt_text`` (the key the
    docstring promises). ``kanban_db_context`` reads that key; when the two
    drift the seat prompt silently never reaches any worker, which round-1's
    ``deployer_prompt`` lookup did (Levi, PR #183 review round 2)."""
    ctx = rr.deployer_seat_context()
    assert ctx.get("prompt_text"), (
        "deployer_seat_context must store the prompt_file body under "
        "'prompt_text'; a renamed key is a silent drop at the consumer")
    assert "prompt_file" in ctx


def test_equal_seats_deactivate(tmp_path, monkeypatch):
    path = tmp_path / "same.yaml"
    path.write_text(
        "kanban:\n  reviewer_roles:\n    roles:\n"
        "      decider: {profile: x}\n      deployer: {profile: X}\n", encoding="utf-8")
    monkeypatch.setattr(rr, "base_home_config_path", lambda: path)
    assert rr.seat_profiles() == (None, None)


# ------------------------------------------------------- legacy single seat


def test_without_seat_table_reviewer_completion_is_terminal(conn, no_seat):
    tid, run_id = _claimed_review(conn)
    assert kb.complete_task(
        conn, tid, summary="APPROVED prose verdict, all criteria met",
        expected_run_id=run_id) is True
    assert kb.get_task(conn, tid).status == "done"
    assert _event(kb.list_events(conn, tid), "deployer_handoff") is None


# ------------------------------------------------ decider seat hand-off


def test_verdict_go_hands_off_to_deployer(conn, seat):
    tid, run_id = _claimed_review(conn, completion_contract="pr-merged")
    summary = "[principal-engineer] VERDICT: go\nAll acceptance criteria verified green."
    assert kb.complete_task(conn, tid, summary=summary, expected_run_id=run_id) is True
    task = kb.get_task(conn, tid)
    # Handed off, not completed.
    assert task.status == "ready"
    assert task.assignee == "ops"
    assert task.current_run_id is None
    # The verdict is now the durable board record deploy_gate reads.
    comments = kb.list_comments(conn, tid)
    verdict_comment = comments[-1]
    assert verdict_comment.author == "principal-engineer"
    assert verdict_comment.body.startswith("[principal-engineer] VERDICT: go")
    assert pp.verdict_from_comments(comments, "principal-engineer") == "go"
    ev = _event(kb.list_events(conn, tid), "deployer_handoff")
    assert ev is not None and _payload(ev)["deployer"] == "ops"
    run = kb.latest_run(conn, tid)
    assert run.outcome == "completed" and run.profile == "principal-engineer"


def test_approve_word_is_also_a_hand_off(conn, seat):
    tid, run_id = _claimed_review(conn, completion_contract="pr-merged")
    summary = "[principal-engineer] VERDICT: approve\nshould-fix items filed as follow-ups."
    assert kb.complete_task(conn, tid, summary=summary, expected_run_id=run_id) is True
    assert kb.get_task(conn, tid).assignee == "ops"


def test_missing_verdict_line_refuses_then_retry_lands(conn, seat):
    tid, run_id = _claimed_review(conn, completion_contract="pr-merged")
    with pytest.raises(kb.DeployerSeatVerdictError) as exc:
        kb.complete_task(conn, tid, summary="All checks pass, ship it.",
                         expected_run_id=run_id)
    assert "VERDICT: go" in str(exc.value)
    task = kb.get_task(conn, tid)
    assert task.status == "running" and task.current_run_id == run_id
    assert _event(kb.list_events(conn, tid), "deployer_handoff_refused") is not None
    # The reviewer fixes the summary inside its own still-open run.
    assert kb.complete_task(
        conn, tid, summary="[principal-engineer] VERDICT: go\ngreen at head",
        expected_run_id=run_id) is True
    assert kb.get_task(conn, tid).assignee == "ops"


def test_prose_mention_of_verdict_does_not_count(conn, seat):
    tid, run_id = _claimed_review(conn, completion_contract="pr-merged")
    with pytest.raises(kb.DeployerSeatVerdictError):
        kb.complete_task(
            conn, tid,
            summary="Review done. I would write [principal-engineer] VERDICT: go here.",
            expected_run_id=run_id)
    assert kb.get_task(conn, tid).status == "running"


def test_wrong_tag_does_not_count(conn, seat):
    tid, run_id = _claimed_review(conn, completion_contract="pr-merged")
    with pytest.raises(kb.DeployerSeatVerdictError):
        kb.complete_task(conn, tid, summary="[builder] VERDICT: go\nship",
                         expected_run_id=run_id)


def test_nogo_refuses_and_request_changes_routes_to_author(conn, seat):
    tid, run_id = _claimed_review(conn, completion_contract="pr-merged")
    with pytest.raises(kb.DeployerSeatVerdictError) as exc:
        kb.complete_task(
            conn, tid, summary="[principal-engineer] VERDICT: no-go\nmust-fix: red test",
            expected_run_id=run_id)
    assert "kanban_request_changes" in str(exc.value)
    ok, implementer = kb.request_changes(conn, tid, reason="must-fix: red test",
                                         expected_run_id=run_id)
    assert (ok, implementer) == (True, "builder")
    task = kb.get_task(conn, tid)
    assert task.status == "ready" and task.assignee == "builder"


def test_decider_ready_lane_run_is_not_a_review(conn, seat):
    """A decider doing ordinary (non-review) work still completes normally."""
    tid = kb.create_task(conn, title="triage sweep", assignee="principal-engineer")
    kb.add_comment(conn, tid, "principal-engineer", "deliverable: none")
    kb.claim_task(conn, tid, claimer="principal-engineer:1")
    run_id = kb.get_task(conn, tid).current_run_id
    assert kb.complete_task(conn, tid, summary="swept; nothing found",
                            expected_run_id=run_id) is True
    assert kb.get_task(conn, tid).status == "done"


def test_force_bypasses_the_seat(conn, seat):
    """``force=True`` is the operator override on the seat fence itself. The
    card is local-only with an explicit ``no-go`` first line — the strongest
    seat refusal shape off the ship chain (see
    test_local_only_explicit_nogo_still_refuses); force closes it anyway,
    exactly the legacy terminal close. A PR-shaped card is NOT used here:
    force skips the seat but not the PR-acceptance machinery, which owns that
    lane separately."""
    tid, run_id = _claimed_review(conn, title="Delete a local directory")
    assert kb.complete_task(conn, tid,
                            summary="[principal-engineer] VERDICT: no-go\n"
                                    "operator rules the deletion accepted",
                            expected_run_id=run_id, force=True) is True
    assert kb.get_task(conn, tid).status == "done"


def test_handoff_pr_url_recorded_in_metadata(conn, seat):
    tid, run_id = _claimed_review(conn, completion_contract="pr-merged")
    assert kb.complete_task(
        conn, tid,
        summary=f"[principal-engineer] VERDICT: go\nShip {PR_URL}; green at head.",
        expected_run_id=run_id) is True
    raw_meta = kb.latest_run(conn, tid).metadata
    meta = json.loads(raw_meta) if isinstance(raw_meta, str) else (raw_meta or {})
    assert meta["deployer_handoff"]["pr_url"] == PR_URL


# ------------------------------------------------- local-only: never in the chain


def test_local_only_card_completes_without_deployer_handoff(conn, seat):
    """t_d182d502 (live: t_68121194, t_f26e65f7). A ``local-only`` card has no
    PR for the deployer seat to merge, so the ship chain must not claim it:
    the decider's ``VERDICT: go`` review-lane completion closes the card
    in place — no ``deployer_handoff`` event, no reassign, and therefore no
    deployer run for the dispatcher to spawn. Before the fix this landed the
    card on ``ops`` at ``ready`` with a merge leg that could never be
    satisfied; only a prose override from the reviewer ever closed it."""
    tid, run_id = _claimed_review(conn, title="Delete a local directory")
    summary = "[principal-engineer] VERDICT: go\nApproved as-is; no deploy gate."
    assert kb.complete_task(conn, tid, summary=summary, expected_run_id=run_id) is True
    task = kb.get_task(conn, tid)
    assert task.status == "done"
    assert task.assignee == "principal-engineer"  # never left the reviewer's hands
    assert _event(kb.list_events(conn, tid), "deployer_handoff") is None


def test_local_only_review_completion_needs_no_verdict_line(conn, seat):
    """The corollary pin: the verdict-line ritual is the deployer hand-off's
    record — deploy_gate reads it off the board before merging. A local-only
    card is outside the chain, so the decider closes it with ordinary prose
    (t_d182d502: before the fix the same refusal fired here too, stranding
    the card in ``running`` with nothing to hand off to — the same dead end,
    one step earlier)."""
    tid, run_id = _claimed_review(conn, title="Prune stale worktrees")
    assert kb.complete_task(conn, tid, summary="Reviewed; pruned clean.",
                            expected_run_id=run_id) is True
    task = kb.get_task(conn, tid)
    assert task.status == "done"
    assert _event(kb.list_events(conn, tid), "deployer_handoff") is None
    assert _event(kb.list_events(conn, tid), "deployer_handoff_refused") is None


def test_local_only_explicit_nogo_still_refuses(conn, seat):
    """Guard pin for the other side of the gate: being off the ship chain
    relaxes the go-side ritual, never the no-go-side fence. A summary whose
    first line is the reviewer's explicit ``VERDICT: no-go`` is a rejection,
    not an approval — closing the card on it would complete work the reviewer
    just refused. Refusal + ``kanban_request_changes`` redirect, card stays
    ``running``."""
    tid, run_id = _claimed_review(conn, title="Delete a local directory")
    with pytest.raises(kb.DeployerSeatVerdictError) as exc:
        kb.complete_task(
            conn, tid,
            summary="[principal-engineer] VERDICT: no-go\ndeleted the wrong dir",
            expected_run_id=run_id)
    assert "kanban_request_changes" in str(exc.value)
    task = kb.get_task(conn, tid)
    assert task.status == "running" and task.current_run_id == run_id
    assert _event(kb.list_events(conn, tid), "deployer_handoff_refused") is not None


def test_legacy_null_contract_stays_out_the_chain(conn, seat):
    """Rows predating the ``completion_contract`` column carry NULL — an
    unknown contract must never route into the deployer lane (fail-closed
    away from the merge leg, the same polarity as validate_contract's
    NULL -> local-only normalisation)."""
    tid, run_id = _claimed_review(conn, title="Old card, no contract column value")
    conn.execute("UPDATE tasks SET completion_contract = NULL WHERE id = ?", (tid,))
    assert kb.complete_task(conn, tid, summary="Reviewed; fine as-is.",
                            expected_run_id=run_id) is True
    assert kb.get_task(conn, tid).status == "done"
    assert _event(kb.list_events(conn, tid), "deployer_handoff") is None


@pytest.mark.parametrize("contract", ["elight/hermes-agent", PR_URL])
def test_publication_contracts_still_hand_off(conn, seat, contract):
    """The gate admits every PR-shaped contract (ask: ``pr-merged``,
    ``OWNER/REPO``, exact PR URL) — gating on the literal string
    ``"pr-merged"`` would strand publication-contract cards exactly like
    local-only cards were stranded, one lane over."""
    tid, run_id = _claimed_review(conn, title="Ship behind the PR",
                                  completion_contract=contract)
    assert kb.complete_task(
        conn, tid, summary="[principal-engineer] VERDICT: go\ngreen at head",
        expected_run_id=run_id) is True
    task = kb.get_task(conn, tid)
    assert task.status == "ready" and task.assignee == "ops"
    assert _event(kb.list_events(conn, tid), "deployer_handoff") is not None


# ------------------------------------------------------------ pr-merged


def test_validate_contract_accepts_pr_merged():
    from hermes_cli.kanban_pr_acceptance import validate_contract
    assert validate_contract("pr-merged") == "pr-merged"
    assert validate_contract(None) == "local-only"
    with pytest.raises(ValueError):
        validate_contract("pr-merged;trust-me")


def _fake_api_factory(state, merged_at, merge_oid="f" * 40):
    """Stand in for `gh api graphql`: pr-merged fetches merge facts only and
    reads `_api(...)["data"]["repository"]`."""
    def fake_api(endpoint, *, query=None, paginate=False, profile_home=None):
        pr = None if state == "MISSING" else {
            "state": state, "mergedAt": merged_at,
            "mergeCommit": {"oid": merge_oid} if merged_at else None,
        }
        return {"data": {"repository": {"pullRequest": pr}}}
    return fake_api


def test_pr_merged_receipts(monkeypatch):
    import hermes_cli.kanban_pr_acceptance as kpa

    monkeypatch.setattr(kpa, "_api", _fake_api_factory("OPEN", None))
    r = kpa.collect_acceptance("pr-merged", PR_URL)
    assert r["ok"] is False and r["classification"] == "unmerged"
    assert "deploy" in r["recovery"].lower()

    monkeypatch.setattr(kpa, "_api", _fake_api_factory("MERGED", "2026-12-06T20:00:00Z"))
    r = kpa.collect_acceptance("pr-merged", PR_URL)
    assert r["ok"] is True and r["classification"] == "merged"
    assert r["merged_at"] == "2026-12-06T20:00:00Z" and r["merge_commit"] == "f" * 40

    monkeypatch.setattr(kpa, "_api", _fake_api_factory("CLOSED", None))
    r = kpa.collect_acceptance("pr-merged", PR_URL)
    assert r["ok"] is False and r["classification"] == "closed"

    r = kpa.collect_acceptance("pr-merged", None)
    assert r["ok"] is False and r["classification"] == "missing"
    assert "published_pr" in r["detail"]

    # A null pullRequest (repo the login cannot read) is an identity failure:
    # collect_acceptance converts it to an auth receipt, never a pass.
    monkeypatch.setattr(kpa, "_api", _fake_api_factory("MISSING", None))
    r = kpa.collect_acceptance("pr-merged", PR_URL)
    assert r["ok"] is False and r["classification"] == "auth"


def test_pr_merged_completion_refused_until_merged(conn, no_seat, monkeypatch):
    """The card's acceptance shape: same PR, same card — refused while the
    mergedAt field is null, terminal the moment it is not."""
    import hermes_cli.kanban_pr_acceptance as kpa

    # Tests never resolve a real profile gh home; acceptance runs "ambient".
    monkeypatch.setattr(kpa, "_assignee_profile_home", lambda assignee: None)
    tid = kb.create_task(conn, title="Deploy PR #999", assignee="ops",
                         completion_contract="pr-merged")
    kb.claim_task(conn, tid, claimer="ops:1")
    run_id = kb.get_task(conn, tid).current_run_id

    monkeypatch.setattr(kpa, "_api", _fake_api_factory("OPEN", None))
    assert kb.complete_task(
        conn, tid, summary="merge blocked; awaiting green CI",
        metadata={"published_pr": PR_URL}, expected_run_id=run_id) is False
    task = kb.get_task(conn, tid)
    assert task.status == "running"
    assert "unmerged" in (task.last_failure_error or "")
    assert _event(kb.list_events(conn, tid), "pr_acceptance") is not None
    # The contract stays pr-merged (no rebinding to the PR URL).
    assert task.completion_contract == "pr-merged"

    monkeypatch.setattr(kpa, "_api", _fake_api_factory("MERGED", "2026-12-06T22:00:00Z"))
    assert kb.complete_task(
        conn, tid, summary="merged via deploy gate at green head",
        metadata={"published_pr": PR_URL}, expected_run_id=run_id) is True
    assert kb.get_task(conn, tid).status == "done"


# ------------------------------------------------------------ worker context


def test_deployer_context_renders_only_with_seat_table(conn, seat):
    tid = kb.create_task(conn, title="Deploy the reviewed PR", assignee="ops")
    ctx = kb.build_worker_context(conn, tid)
    assert "Deployer seat" in ctx and "deploy_gate" in ctx


def test_deployer_context_absent_without_seat_table(conn, no_seat):
    tid = kb.create_task(conn, title="Deploy the reviewed PR", assignee="ops")
    ctx = kb.build_worker_context(conn, tid)
    assert "Deployer seat" not in ctx


def test_deployer_seat_prompt_file_reaches_worker_context(conn, tmp_path, monkeypatch):
    """End-to-end half of the contract (Levi's round-2 ask): give the seat a
    real ``prompt_file`` and a line from it must appear verbatim in the
    worker context, not just the section header. The header-only assertion
    this replaces passed while the whole prompt was being dropped by a
    producer/consumer key mismatch, so the discriminator is the body."""
    prompt = tmp_path / "deployer.md"
    marker = "EXTERMINATE-THE-SILENT-KEY-MISMATCH-42"
    prompt.write_text(
        f"# Deployer seat\n\n{marker}: always paste the [gate] evidence lines.\n",
        encoding="utf-8")
    cfg = tmp_path / "seat-config.yaml"
    cfg.write_text(
        "kanban:\n  reviewer_roles:\n    roles:\n"
        "      decider: {profile: principal-engineer}\n"
        f"      deployer: {{profile: ops, prompt_file: {prompt}}}\n",
        encoding="utf-8")
    monkeypatch.setattr(rr, "base_home_config_path", lambda: cfg)
    tid = kb.create_task(conn, title="Deploy the reviewed PR", assignee="ops")
    ctx = kb.build_worker_context(conn, tid)
    assert "Deployer seat" in ctx
    assert marker in ctx, (
        "the prompt_file body must ride into the worker context under the "
        "key kanban_db_context reads; a header-only render is the defect")
