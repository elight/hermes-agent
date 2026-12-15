# house: t_7c616cfd — the reviewer attestation is the CI replacement for no-CI repos
"""Reviewer-attestation mechanics (card t_7c616cfd, Evan's 2026-12-14 ruling).

``elight/hermes-agent`` left per-PR CI. Wherever a gate needed "CI green at
head", for a repo on ``kanban.pr_hold.no_ci_repos`` the green-equivalent is the
software-lifecycle reviewer attestation: the PR shows a review request AND a
comment/review body that names the attestation marker with the CURRENT head
sha. Silence never satisfies it — absence of an attestation reads exactly like
absence of a green check did.

Fake the boundary (the opener), not the logic — tests/AGENTS.md style, same
``_gh_with`` pattern as ``test_deploy_pipeline_gates.py``.
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from hermes_cli import pr_pipeline as pp
from hermes_cli.pr_pipeline import PipelineError

HEAD = "a" * 40
ATT_RE = "attestation"


# ------------------------------------------------------------------ pure matcher


def test_match_requires_marker_and_this_head() -> None:
    assert pp.attestation_match(
        f"Reviewer attestation at head {HEAD}: tests built + targeted checks green",
        HEAD)
    assert pp.attestation_match(
        "ATTESTATION at head " + HEAD.upper(), HEAD)  # case-insensitive both sides


def test_match_accepts_abbreviated_sha_prefix() -> None:
    assert pp.attestation_match(f"attestation at head {HEAD[:10]}", HEAD)


def test_no_match_without_marker_or_with_other_head() -> None:
    other = "b" * 40
    # marker alone names no head
    assert not pp.attestation_match("all tests pass, attestation pending", HEAD)
    # head alone is not an attestation
    assert not pp.attestation_match(f"head is {HEAD} now", HEAD)
    # attestation for a DIFFERENT head never satisfies this head
    assert not pp.attestation_match(f"attestation at head {other}", HEAD)
    # a sha prefix that diverges from this head does not match
    assert not pp.attestation_match(f"attestation at head {HEAD[:9]}0", HEAD)


def test_match_rejects_short_tokens_and_bad_heads() -> None:
    assert not pp.attestation_match("attestation at head abc123", HEAD)  # < 7 hex
    assert not pp.attestation_match("attestation at head " + HEAD, "too")


# ------------------------------------------------------------------ GitHub read


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


def _gh_with(script):
    remaining = list(script)
    calls = []

    def opener(request, timeout):
        calls.append(request)
        item = remaining.pop(0)
        if isinstance(item, Exception):
            raise item
        return FakeResponse(json.dumps(item).encode())

    return pp.GitHub(env={}, opener=opener, sleep=lambda s: None, attempts=1), calls


def _att_comment(sha=HEAD) -> dict:
    return {"user": {"login": "principal-engineer"},
            "body": f"Reviewer attestation at head {sha}: tests that should've been "
                    f"built are in the diff; scripts/check + targeted tests green."}


def test_attestation_at_head_green_when_reviewed_and_commented() -> None:
    gh, calls = _gh_with([
        [{"id": 1, "state": "APPROVED", "body": "VERDICT line lives on the card"}],  # reviews
        {"users": []},                                   # requested reviewers
        [_att_comment()],                                # issue comments (newest first)
    ])
    ok, evidence = gh.attestation_at_head("elight/hermes-agent", 42, HEAD)
    assert ok is True
    joined = "\n".join(evidence)
    assert "principal-engineer" in joined and "attestation" in joined.lower()
    assert len(calls) == 3


def test_attestation_requires_review_state_too() -> None:
    """An attestation-shaped comment with NO review request and NO submitted
    review is not the attestation form — the review-request half is load-bearing."""
    gh, _ = _gh_with([
        [],                    # no reviews
        {"users": []},         # no requested reviewers
        [_att_comment()],
    ])
    ok, evidence = gh.attestation_at_head("elight/hermes-agent", 42, HEAD)
    assert ok is False
    assert any("review" in line.lower() for line in evidence)


def test_attestation_absent_when_marker_missing_everywhere() -> None:
    gh, _ = _gh_with([
        [{"id": 1, "state": "COMMENTED", "body": "reviewed, waiting on receipts"}],
        {"users": [{"login": "principal-engineer"}]},
        [{"user": {"login": "code-monkey"}, "body": "pushed fixes, head moved"}],
    ])
    ok, _evidence = gh.attestation_at_head("elight/hermes-agent", 42, HEAD)
    assert ok is False


def test_attestation_stale_head_does_not_count() -> None:
    """An attestation naming an older head is void the moment the head moves —
    exactly like a green check at an old sha. A new head needs a new attestation."""
    gh, _ = _gh_with([
        [{"id": 1, "state": "APPROVED", "body": "ship it"}],
        {"users": []},
        [_att_comment(sha="b" * 40)],
    ])
    ok, _evidence = gh.attestation_at_head("elight/hermes-agent", 42, HEAD)
    assert ok is False


def test_attestation_review_body_alone_can_attest() -> None:
    gh, _ = _gh_with([
        [{"id": 1, "state": "APPROVED",
          "body": f"attestation at head {HEAD}: targeted checks green"}],
        {"users": []},
        [],
    ])
    ok, _evidence = gh.attestation_at_head("elight/hermes-agent", 42, HEAD)
    assert ok is True


def test_attestation_evidence_names_author_kind_and_review_state() -> None:
    """F2 (t_7c616cfd review round 1): the GitHub leg cannot prove identity
    (every fleet actor posts as elight under shared auth), so it is a marker
    tripwire whose EVIDENCE must show the reader what satisfied it. Every hit
    names its author login, artifact kind, and review state — including the
    implementer-self-attests shape, which is exactly why the board verdict
    lane (t_02d5f3a3) is the identity-bound gate."""
    gh, _ = _gh_with([
        [{"id": 1, "state": "COMMENTED", "user": {"login": "code-monkey"},
          "body": f"attestation at head {HEAD}: author's own review receipt"}],
        {"users": []},
        [{"user": {"login": "code-monkey"},
          "body": f"attestation at head {HEAD}: author's own comment"}],
    ])
    ok, evidence = gh.attestation_at_head("elight/hermes-agent", 42, HEAD)
    assert ok is True  # genuinely satisfiable by the author — the documented tripwire
    joined = "\n".join(evidence)
    assert "attestation in review body by code-monkey (review state: commented)" in joined
    assert ("attestation in comment by code-monkey "
            "(artifact: issue comment, no review state)") in joined


def test_attestation_unreadable_raises_never_falsifies() -> None:
    """A dead API must raise (callers fail closed), never answer 'attested'."""
    gh, _ = _gh_with([PipelineError("simulated: reviews endpoint down"), {}, {}])
    with pytest.raises(PipelineError):
        gh.attestation_at_head("elight/hermes-agent", 42, HEAD)


def test_attestation_comments_paged_newest_first() -> None:
    """The read scans comments newest-first (an attestation always postdates the
    final head push); page 2 is only consulted while the page is full."""
    page = [{"user": {"login": f"u{i}"}, "body": "noise"} for i in range(100)]
    gh, calls = _gh_with([
        [], {"users": [{"login": "principal-engineer"}]},
        page,      # page 1: full, keep going
        [_att_comment()],   # page 2: attestation found
    ])
    ok, _evidence = gh.attestation_at_head("elight/hermes-agent", 42, HEAD)
    assert ok is True
    assert "sort=created" in str(calls[2].full_url) and "direction=desc" in str(calls[2].full_url)
    assert "page=2" in str(calls[3].full_url)


# ------------------------------------------------------------------ no-CI config


@pytest.fixture()
def _no_real_config(monkeypatch):
    """Pin the config read: no_ci_repos must answer from the monkeypatched block
    only, never a developer's real ~/.hermes/config.yaml."""
    import hermes_cli.config as cfgmod

    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: {})


def _set_cfg(monkeypatch, block):
    import hermes_cli.config as cfgmod

    monkeypatch.setattr(cfgmod, "load_config",
                        lambda *a, **k: {"kanban": {"pr_hold": block}})


def test_no_ci_repos_default_empty(_no_real_config) -> None:
    assert pp.no_ci_repos() == frozenset()
    assert pp.is_no_ci_repo("elight/hermes-agent") is False
    assert pp.is_no_ci_repo("elight/llmbox") is False


def test_no_ci_repos_list_matches_case_insensitive(monkeypatch) -> None:
    _set_cfg(monkeypatch, {"no_ci_repos": ["Elight/Hermes-Agent"]})
    assert pp.is_no_ci_repo("elight/hermes-agent") is True
    assert pp.is_no_ci_repo("elight/llmbox") is False


def test_no_ci_repos_garbage_falls_back_to_empty(monkeypatch) -> None:
    _set_cfg(monkeypatch, {"no_ci_repos": "not-a-list"})
    assert pp.no_ci_repos() == frozenset()
    _set_cfg(monkeypatch, {"no_ci_repos": [42, "", "no-slash"]})
    assert pp.no_ci_repos() == frozenset()


def test_no_ci_silence_never_reads_green(_no_real_config) -> None:
    """The global posture survives the exception: an UNLISTED repo still fails
    closed on silence (this is the llmbox promise, restated as a test)."""
    gh, _ = _gh_with([
        {"state": "pending", "statuses": [], "total": None},   # silent statuses
        {"total_count": 0, "check_runs": []},                  # silent check-runs
    ])
    state, non_green, _ev = gh.ci_state_at_head("elight/llmbox", HEAD)
    assert state == "pending"
    assert non_green == []  # silence is pending-forever, not a pass — fail closed


# ------------------------------------------------- board attestation (t_02d5f3a3)
#
# The identity-bound fact: GitHub authorship is identity-blind under the shared
# elight login (the t_7c616cfd probe measured the PR author's own comment
# attesting), so the sufficient attestation for a no-CI repo is a comment on
# the CARD authored by the reviewer profile naming the head sha. Board
# authorship is recorded per writing process — profile-bound.


from types import SimpleNamespace  # mirrors the kanban_db.Comment record shape


def _bc(author: str, body: str, cid: int = 1) -> SimpleNamespace:
    return SimpleNamespace(id=cid, author=author, body=body)


REVIEWER = "principal-engineer"
OLD = "b" * 40  # a superseded head: an attestation naming it must not carry over


def test_board_attestation_reviewer_comment_naming_head_attests() -> None:
    comments = [
        _bc("code-monkey", f"receipt: gate green at {HEAD[:10]}"),
        _bc(REVIEWER, f"attestation at head {HEAD}; receipts on the PR", cid=42),
    ]
    ok, evidence = pp.board_attestation_at_head(comments, HEAD, REVIEWER)
    assert ok is True
    joined = " ".join(evidence)
    assert "PRESENT" in joined and "comment 42" in joined
    assert f"authored by '{REVIEWER}'" in joined


def test_board_attestation_author_role_comment_does_not_attest() -> None:
    """The probe's exact defect shape: the author's own attesting body must
    never certify — and it stays VISIBLE in the evidence as not counted."""
    comments = [_bc("code-monkey", f"attestation for reviewers: green at {HEAD[:10]}")]
    ok, evidence = pp.board_attestation_at_head(comments, HEAD, REVIEWER)
    assert ok is False
    joined = " ".join(evidence)
    assert "ABSENT" in joined
    assert "not counted" in joined and "code-monkey" in joined


def test_board_attestation_wrong_head_does_not_attest() -> None:
    ok, _evidence = pp.board_attestation_at_head(
        [_bc(REVIEWER, f"attestation at head {OLD}")], HEAD, REVIEWER)
    assert ok is False


def test_board_attestation_requires_the_marker_word() -> None:
    """A reviewer comment that merely names the head (a VERDICT line does) is
    not an attestation — same handshake contract as the GitHub leg."""
    ok, _evidence = pp.board_attestation_at_head(
        [_bc(REVIEWER, f"[{REVIEWER}] VERDICT: go — head {HEAD}")], HEAD, REVIEWER)
    assert ok is False


def test_board_attestation_silence_never_attests() -> None:
    ok, evidence = pp.board_attestation_at_head([], HEAD, REVIEWER)
    assert ok is False
    assert "ABSENT" in " ".join(evidence)


def test_board_attestation_accepts_abbreviated_head_prefix() -> None:
    ok, _evidence = pp.board_attestation_at_head(
        [_bc(REVIEWER, f"attestation at {HEAD[:9]}")], HEAD, REVIEWER)
    assert ok is True


def test_board_attestation_missing_author_never_matches() -> None:
    """A record without a recorded author is identity-unbound by definition."""
    body = f"attestation at head {HEAD}"
    ok, _evidence = pp.board_attestation_at_head(
        [SimpleNamespace(id=7, body=body)], HEAD, REVIEWER)
    assert ok is False
