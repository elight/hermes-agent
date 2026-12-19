"""Tests for the ship-pipeline gates (card t_c5701324).

Four surfaces, all offline (no network, no board DB):

* ``hermes_cli.pr_pipeline`` — the verdict-line contract, the ``## Rollback`` section rule,
  and the GitHub client's fail-closed behaviour (fake opener raising HTTP errors).
* ``hermes_cli.deploy_gate`` — ops's pre-merge gate: refuses without a go verdict, refuses
  without green CI at the PR head, refuses without a rollback plan, refuses when main
  drifted past the reviewed head (card t_a4978d29), and fails closed when GitHub is
  unreadable. 0/2/3 exit codes.
* ``hermes_cli.deploy_gate.MainDriftProbe`` — the merge-time ancestry rule: scripted-git
  unit tests pin the command shapes, and an end-to-end test against a real local git
  repo proves the fetch/ancestry behaviour the rule claims (card t_a4978d29).
* ``scripts.check_pr_rollback`` — the CI step: fails a PR body without ``## Rollback``,
  passes a compliant one, passes a non-PR build, fails closed on lookup errors.

Style per tests/AGENTS.md: fake the boundary (opener/gh/git), not the logic under test.
"""

from __future__ import annotations

import email.message
import io
import json
import os
import shutil
import subprocess
import urllib.error
from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_cli import deploy_gate, pr_pipeline
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
from hermes_cli.pr_pipeline import PipelineError

REPO = "elight/hermes-agent"
SHA = "a" * 40
PROFILE = "principal-engineer"
TIP = "d" * 40   # a fresh origin/<base> tip
MB = "c" * 40    # the merge-base of that tip and the PR head (the reviewed base)


@dataclass
class Comment:
    """Stand-in for kanban_db.Comment: the verdict lane reads .author, .body and .id
    (the id names the comment lane in the evidence line, card t_fd733cdd)."""

    author: str
    body: str
    id: int = 0


def _pull(body: str, *, state: str = "open", sha: str = SHA, base_ref: str = "main",
          base_repo: str = REPO) -> dict:
    return {
        "number": 134, "state": state, "body": body, "head": {"sha": sha},
        "base": {"ref": base_ref, "repo": {"full_name": base_repo}},
    }


class FakeGitHub:
    """pr_pipeline.GitHub stand-in returning canned answers (or raising PipelineError)."""

    def __init__(self, *, pr=None, ci=None, boom=None, att=None):
        self._pr = pr if pr is not None else _pull(BODY_OK)
        self._ci = ci if ci is not None else (
            "success", [], ["statuses: 1 green (ci/woodpecker/manual/gate)", "check-runs: none"])
        self._boom = boom
        self._att = att if att is not None else (True, ["attestation at head: attested"])
        self.ci_calls = []
        self.att_calls = []

    def pull_request(self, repo, number):
        if self._boom == "pr":
            raise PipelineError("simulated: GitHub unreachable")
        return self._pr

    def ci_state_at_head(self, repo, sha):
        self.ci_calls.append((repo, sha))
        if self._boom == "ci":
            raise PipelineError("simulated: status endpoint down")
        return self._ci

    def attestation_at_head(self, repo, number, head_sha):
        self.att_calls.append((repo, number, head_sha))
        if self._boom == "att":
            raise PipelineError("simulated: attestation read down")
        return self._att

    def open_prs_for_commit(self, repo, sha):
        if self._boom == "prs":
            raise PipelineError("simulated: commit->PR lookup down")
        return [] if self._pr.get("state") != "open" else [self._pr]


class FakeDrift:
    """``MainDriftProbe`` stand-in: a canned ``DriftVerdict``, or PipelineError.

    Accepts (and ignores) ``merge_product`` — the merge-product proof has its own
    stand-ins in tests/hermes_cli/test_deploy_gate_merge_product.py; this seam stays
    the verdict/ancestry lane only.
    """

    def __init__(self, *, verdict=None, boom=None):
        self._verdict = verdict if verdict is not None else deploy_gate.DriftVerdict(
            ancestor=True, main_tip=SHA, reviewed_base=SHA)
        self._boom = boom
        self.calls = []

    def probe(self, *, repo, pr_number, base_ref, head, merge_product=False):
        self.calls.append({"repo": repo, "pr_number": pr_number,
                           "base_ref": base_ref, "head": head})
        if self._boom:
            raise PipelineError("simulated: git fetch origin unreachable")
        return self._verdict


class FakeResponse(io.BytesIO):
    """Minimal urllib response: context manager over a JSON body."""

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://api.github.com/x", code, "boom", email.message.Message(), None)


def _gh_with(script, *, attempts=3):
    """GitHub client whose opener replays `script`: Exception instances are raised, other
    objects are returned as JSON responses. Records calls and sleeps for assertions."""
    remaining = list(script)
    calls = []
    sleeps = []

    def opener(request, timeout):
        calls.append((request, timeout))
        if not remaining:
            raise AssertionError("opener called past the scripted responses")
        item = remaining.pop(0)
        if isinstance(item, Exception):
            raise item
        return FakeResponse(json.dumps(item).encode())

    return pr_pipeline.GitHub(env={}, opener=opener, sleep=sleeps.append, attempts=attempts), calls, sleeps


# --- canned CI payloads (shapes copied from the live GitHub REST API) ---------------------


def _statuses(state: str, statuses: list[dict]) -> dict:
    """Combined commit-status report, as /commits/{sha}/status answers it."""
    return {"state": state, "statuses": statuses, "total": len(statuses) or None}


def _check_runs(runs: list[dict]) -> dict:
    """One page of /commits/{sha}/check-runs."""
    return {"total_count": len(runs), "check_runs": list(runs)}


def _run(name: str, status: str = "completed", conclusion: str | None = "success") -> dict:
    run = {"name": name, "status": status}
    if conclusion is not None:
        run["conclusion"] = conclusion
    return run


# --- rollback section rule ---------------------------------------------------------------

BODY_OK = """## Summary
Adds the deployer gate.

## Rollback
- `git revert <merge-sha>` on main and push
- ops redeploys main and re-runs the version check

## Test plan
pytest
"""

BODY_MISSING = """## Summary
Adds the deployer gate.

## Test plan
pytest
"""

BODY_NO_STEPS = """## Summary
x

## Rollback
Just revert the PR if anything goes wrong.
"""

BODY_IRREVERSIBLE_OK = """## Rollback
IRREVERSIBLE DATA MIGRATION — rewrites the kanban task_links rows.
- Data store: kanban.db shared board database
- Backup command: `sqlite3 kanban.db ".backup /srv/backups/kanban-pre.sqlitedb"`
- Backup lands: `/srv/backups/` on llmbox
- Restore command: `sqlite3 kanban.db ".restore /srv/backups/kanban-pre.sqlitedb"` after stopping the gateway
"""

BODY_IRREVERSIBLE_MISSING_FIELD = """## Rollback
IRREVERSIBLE DATA MIGRATION
- Data store: kanban.db
- Restore command: `sqlite3 kanban.db ".restore ..."`
"""


class TestRollbackSection:
    def test_missing_section_fails(self):
        assert pr_pipeline.check_rollback_section(BODY_MISSING) == [pr_pipeline.NO_SECTION]

    def test_prose_only_section_fails(self):
        assert pr_pipeline.check_rollback_section(BODY_NO_STEPS) == [pr_pipeline.NO_STEPS]

    def test_step_list_passes(self):
        assert pr_pipeline.check_rollback_section(BODY_OK) == []

    def test_fenced_commands_count_as_steps(self):
        body = "## Rollback\n```bash\ngit revert d00d57\n```\n"
        assert pr_pipeline.check_rollback_section(body) == []

    def test_case_insensitive_header_and_h3_survive(self):
        body = "## rollback\n### manual\n- revert the merge commit\n"
        assert pr_pipeline.check_rollback_section(body) == []

    def test_section_ends_at_next_h2_not_h3(self):
        # A rollback section that swallowed the next h2 would let that section's bullets pass.
        section = pr_pipeline.rollback_section(BODY_OK)
        assert section is not None
        assert "pytest" not in section

    def test_irreversible_needs_all_four_fields(self):
        assert pr_pipeline.check_rollback_section(BODY_IRREVERSIBLE_OK) == []
        reasons = pr_pipeline.check_rollback_section(BODY_IRREVERSIBLE_MISSING_FIELD)
        assert len(reasons) == 2
        assert any("Backup command" in r for r in reasons)
        assert any("Backup lands" in r for r in reasons)

    def test_irreversible_words_outside_section_ignored(self):
        body = "## Summary\nThis is not an IRREVERSIBLE DATA MIGRATION.\n\n" + BODY_OK
        assert pr_pipeline.check_rollback_section(body) == []

    def test_empty_body_fails(self):
        assert pr_pipeline.check_rollback_section("") == [pr_pipeline.NO_SECTION]


# --- verdict contract ----------------------------------------------------------------------


class TestVerdict:
    def _v(self, *comments):
        return pr_pipeline.verdict_from_comments(comments, PROFILE)

    def test_go_line_counts(self):
        assert self._v(Comment(PROFILE, "[principal-engineer] VERDICT: go\nship it")) == "go"

    def test_approve_is_legacy_go(self):
        assert self._v(Comment(PROFILE, "[principal-engineer] VERDICT: approve")) == "go"

    def test_no_go_blocks(self):
        assert self._v(Comment(PROFILE, "[principal-engineer] VERDICT: no-go\nblocked on X")) == "no-go"

    def test_last_verdict_wins(self):
        comments = [
            Comment(PROFILE, "[principal-engineer] VERDICT: no-go\nfirst pass"),
            Comment(PROFILE, "[principal-engineer] VERDICT: go\nfixed in 2nd round"),
        ]
        assert self._v(*comments) == "go"

    def test_other_profiles_verdict_ignored(self):
        assert self._v(Comment("ops", "[ops] VERDICT: go")) is None

    def test_tag_must_match_author(self):
        # A comment authored by a non-reviewer cannot fake the tag.
        assert self._v(Comment("random-passersby", "[principal-engineer] VERDICT: go")) is None

    def test_prose_mention_does_not_count(self):
        body = "Notes.\n[principal-engineer] VERDICT: go\nwas the requested wording."
        assert self._v(Comment(PROFILE, body)) is None

    def test_no_comments_is_none(self):
        assert self._v() is None


# --- GitHub client fail-closed behaviour --------------------------------------------------------


class TestGitHubClient:
    def test_rate_limit_is_pipeline_error_not_retry(self):
        gh, calls, sleeps = _gh_with([_http_error(403)])
        with pytest.raises(PipelineError, match="rate limit"):
            gh.pull_request(REPO, 134)
        assert len(calls) == 1  # never hammer a refusing API
        assert sleeps == []

    def test_404_is_pipeline_error(self):
        gh, calls, _ = _gh_with([_http_error(404)])
        with pytest.raises(PipelineError, match="404"):
            gh.pull_request(REPO, 134)
        assert len(calls) == 1

    def test_transient_urlerror_retries_then_raises(self):
        gh, calls, sleeps = _gh_with([urllib.error.URLError("down")] * 3, attempts=3)
        with pytest.raises(PipelineError, match="gave up"):
            gh.pull_request(REPO, 134)
        assert len(calls) == 3
        assert len(sleeps) == 2  # backoff between attempts, none before the first

    def test_commit_to_pr_lookup_uses_pulls_endpoint(self):
        # Pipeline 150 (2026-12-05) proved the endpoint spelling is load-bearing:
        # /pull-requests answers HTTP 422 and the gate fails closed. Pin the URL
        # so a regression is caught offline, not in CI.
        gh, calls, _ = _gh_with([[{"number": 134, "state": "open"}], _pull(BODY_OK)])
        pulls = gh.open_prs_for_commit(REPO, SHA)
        assert calls[0][0].full_url.endswith(f"/repos/{REPO}/commits/{SHA}/pulls")
        assert [p["number"] for p in pulls] == [134]

    def test_commit_to_pr_lookup_rejects_non_list_response(self):
        gh, _, _ = _gh_with([{"message": "surprise object"}])
        with pytest.raises(PipelineError, match="expected a list"):
            gh.open_prs_for_commit(REPO, SHA)

    def test_transient_recovers(self):
        gh, calls, sleeps = _gh_with(
            [urllib.error.URLError("blip"),
             _statuses("success", [{"context": "ci/woodpecker/manual/gate", "state": "success"}]),
             _check_runs([])],
            attempts=3,
        )
        assert gh.ci_state_at_head(REPO, SHA)[0] == "success"
        assert len(calls) == 3  # retry leg + status report + check-runs page
        assert len(sleeps) == 1  # backoff between attempts, none before the first

    def test_silence_in_both_sources_reports_pending(self):
        # The doctrine: silence never satisfies the green rule. firecrawl-ebay's
        # status API answers exactly this payload at every head; with no
        # check-runs either, the union must still refuse as pending.
        gh, _, _ = _gh_with([_statuses("pending", []), _check_runs([])])
        state, non_green, sources = gh.ci_state_at_head(REPO, SHA)
        assert (state, non_green) == ("pending", [])
        assert sources == ["statuses: none", "check-runs: none"]

    def test_non_green_contexts_listed(self):
        payload = _statuses("failure", [
            {"context": "ci/woodpecker/manual/gate", "state": "success"},
            {"context": "rollback-plan", "state": "failure"},
        ])
        gh, _, _ = _gh_with([payload, _check_runs([])])
        state, non_green, _ = gh.ci_state_at_head(REPO, SHA)
        assert state == "failure"
        assert non_green == ["rollback-plan"]

    def test_token_header_and_timeout_argument(self):
        seen = {}

        def opener(request, timeout):
            seen["auth"] = request.get_header("Authorization")
            seen["timeout"] = timeout
            return FakeResponse(b"{}")

        gh = pr_pipeline.GitHub(env={"GH_TOKEN": "t"}, opener=opener, sleep=lambda s: None)
        gh.pull_request(REPO, 1)
        assert seen["auth"] == "Bearer t"
        assert seen["timeout"] == pr_pipeline.FETCH_TIMEOUT_S  # HX006: timeout is threaded down

    def test_no_token_no_header(self):
        seen = {}

        def opener(request, timeout):
            seen["auth"] = request.get_header("Authorization")
            return FakeResponse(b"{}")

        pr_pipeline.GitHub(env={}, opener=opener, sleep=lambda s: None).pull_request(REPO, 1)
        assert seen["auth"] is None


class TestCiStateCombined:
    """The union matrix of the two GitHub CI APIs (card t_1f62519a).

    GitHub Actions posts results ONLY as check-runs; the Woodpecker house gate posts
    ONLY commit statuses. No repo is obliged to use both, so ci_state_at_head reads
    both and the worse source wins: failure > pending > success; a silent source
    contributes nothing, silence in BOTH is pending (fail closed).
    """

    def _ci(self, status_payload, checks_payload):
        gh, calls, _ = _gh_with([status_payload, checks_payload])
        return gh.ci_state_at_head(REPO, SHA), calls

    # --- one source only ------------------------------------------------------------

    def test_statuses_only_green_stays_success(self):
        # Regression guard for the Woodpecker/llmbox era: check-run silence must not
        # veto a green combined status.
        (state, non_green, sources), _ = self._ci(
            _statuses("success", [{"context": "ci/woodpecker/manual/gate", "state": "success"}]),
            _check_runs([]))
        assert (state, non_green) == ("success", [])
        assert "ci/woodpecker/manual/gate" in sources[0]
        assert sources[1] == "check-runs: none"

    def test_check_runs_only_green_is_success(self):
        # elight/firecrawl-ebay PR #8 head f741cd7ad1: the status API answers
        # {"state": "pending", "statuses": []} forever while Actions is fully green.
        (state, non_green, sources), calls = self._ci(
            _statuses("pending", []),
            _check_runs([_run("pytest (3.11)"), _run("pytest (3.12)")]))
        assert (state, non_green) == ("success", [])
        assert "check-runs: 2 green" in sources[1]
        assert "pytest (3.11)" in sources[1] and "pytest (3.12)" in sources[1]
        # Endpoint spelling and call order are load-bearing (scripted replay and the
        # /pulls-vs-/pull-requests lesson both say pin them).
        assert calls[0][0].full_url.endswith(f"/repos/{REPO}/commits/{SHA}/status")
        assert calls[1][0].full_url.endswith(
            f"/repos/{REPO}/commits/{SHA}/check-runs?per_page=100&page=1")

    def test_check_run_failure_refuses(self):
        (state, non_green, _), _ = self._ci(
            _statuses("pending", []),
            _check_runs([_run("pytest (3.11)"),
                         _run("pytest (3.12)", conclusion="failure")]))
        assert state == "failure"
        assert non_green == ["check:pytest (3.12) [failure]"]

    @pytest.mark.parametrize("conclusion", [
        "failure", "timed_out", "action_required", "cancelled",
        "startup_failure", "stale", None,
    ])
    def test_completed_bad_conclusion_is_failure(self, conclusion):
        (state, non_green, _), _ = self._ci(
            _statuses("pending", []), _check_runs([_run("build", conclusion=conclusion)]))
        assert state == "failure"
        assert len(non_green) == 1 and non_green[0].startswith("check:build [")

    @pytest.mark.parametrize("status", ["queued", "in_progress", "waiting"])
    def test_uncompleted_check_run_is_pending(self, status):
        (state, non_green, _), _ = self._ci(
            _statuses("pending", []), _check_runs([_run("build", status=status)]))
        assert state == "pending"
        assert non_green == [f"check:build [{status}]"]

    @pytest.mark.parametrize("conclusion", ["success", "skipped", "neutral"])
    def test_green_conclusions_are_green(self, conclusion):
        (state, non_green, _), _ = self._ci(
            _statuses("pending", []), _check_runs([_run("build", conclusion=conclusion)]))
        assert (state, non_green) == ("success", [])

    # --- both sources: worse wins -----------------------------------------------------

    def test_both_green_is_success(self):
        (state, non_green, sources), _ = self._ci(
            _statuses("success", [{"context": "ci/woodpecker/manual/gate", "state": "success"}]),
            _check_runs([_run("pytest (3.11)")]))
        assert (state, non_green) == ("success", [])
        assert "1 green" in sources[0] and "1 green" in sources[1]

    def test_status_failure_beats_check_success(self):
        (state, non_green, _), _ = self._ci(
            _statuses("failure", [{"context": "rollback-plan", "state": "failure"}]),
            _check_runs([_run("pytest (3.11)")]))
        assert state == "failure"
        assert non_green == ["rollback-plan"]

    def test_check_failure_beats_status_success(self):
        (state, non_green, _), _ = self._ci(
            _statuses("success", [{"context": "ci/woodpecker/manual/gate", "state": "success"}]),
            _check_runs([_run("pytest (3.12)", conclusion="failure")]))
        assert state == "failure"
        assert non_green == ["check:pytest (3.12) [failure]"]

    def test_status_pending_beats_check_success(self):
        (state, _, _), _ = self._ci(
            _statuses("pending", [{"context": "ci/woodpecker/push/build", "state": "pending"}]),
            _check_runs([_run("pytest (3.11)")]))
        assert state == "pending"

    def test_check_pending_beats_status_success(self):
        (state, _, _), _ = self._ci(
            _statuses("success", [{"context": "ci/woodpecker/manual/gate", "state": "success"}]),
            _check_runs([_run("pytest (3.11)", status="in_progress")]))
        assert state == "pending"

    # --- listing integrity ------------------------------------------------------------

    def test_pagination_collects_every_page(self):
        page1 = {"total_count": 150, "check_runs": [_run(f"run {i}") for i in range(100)]}
        page2 = {"total_count": 150,
                 "check_runs": [_run(f"run {i}", conclusion="failure") for i in range(100, 150)]}
        gh, calls, _ = _gh_with([_statuses("pending", []), page1, page2])
        state, non_green, _ = gh.ci_state_at_head(REPO, SHA)
        assert state == "failure"  # a red run past page 1 must not be missed
        assert len(non_green) == 50
        assert len(calls) == 3  # status + both check-run pages
        assert calls[2][0].full_url.endswith(
            f"/repos/{REPO}/commits/{SHA}/check-runs?per_page=100&page=2")

    def test_partial_listing_refuses_instead_of_guessing(self):
        big = [_run(f"run {i}") for i in range(100)]
        pages = [_statuses("pending", [])] + [{"total_count": 5000, "check_runs": big}] * 10
        gh, _, _ = _gh_with(pages)
        with pytest.raises(PipelineError, match="partial listing"):
            gh.ci_state_at_head(REPO, SHA)

    def test_malformed_check_runs_payload_is_pipeline_error(self):
        gh, _, _ = _gh_with([_statuses("pending", []), {"message": "surprise object"}])
        with pytest.raises(PipelineError, match="check_runs"):
            gh.ci_state_at_head(REPO, SHA)


class TestResolveRepo:
    @pytest.mark.parametrize("url", [
        "https://github.com/elight/hermes-agent.git",
        "https://github.com/elight/hermes-agent",
        "git@github.com:elight/hermes-agent.git",
        "ssh://git@github.com/elight/hermes-agent",
    ])
    def test_remote_spellings(self, url):
        assert pr_pipeline._slug_from_url(url) == "elight/hermes-agent"

    def test_env_ci_repo(self):
        assert pr_pipeline.resolve_repo(None, env={"CI_REPO": "elight/hermes-agent"}) == \
            "elight/hermes-agent"

    def test_env_owner_name(self):
        env = {"CI_REPO_OWNER": "elight", "CI_REPO_NAME": "hermes-agent"}
        assert pr_pipeline.resolve_repo(None, env=env) == "elight/hermes-agent"

    def test_unresolvable_raises(self):
        with pytest.raises(PipelineError):
            pr_pipeline.resolve_repo("not a repo", env={}, cwd="/nonexistent-xyz")


# --- deploy_gate: the card's "both refusals" plus fail-closed --------------------------------


def _comments(*verdicts):
    return [Comment(PROFILE, f"[{PROFILE}] VERDICT: {v}") for v in verdicts]


@pytest.fixture(autouse=True)
def _pin_no_ci_config(monkeypatch):
    """The no-CI list is a config read; pin it module-wide so no test in this
    file can silently follow the developer's (or the fleet's post-t_7c616cfd)
    ``~/.hermes/config.yaml``. Tests that want a no-CI repo say so explicitly."""
    import hermes_cli.config as cfgmod

    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: {})


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Scratch board in a hermetic temp home (same recipe as tests/hermes_cli/
    test_kanban_cli.py) — the board-read legs of the reviewer-record signer
    resolution (card t_35134d0b) run against it, never the live board."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _set_no_ci(monkeypatch, *repos):
    import hermes_cli.config as cfgmod

    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: {
        "kanban": {"pr_hold": {"no_ci_repos": list(repos)}}})


def _evaluate(gh, comments, drift=None, no_ci=False):
    return deploy_gate.evaluate(repo=REPO, pr_number=134, task_id="t_x",
                                profile=PROFILE, gh=gh, comments=comments,
                                drift=drift if drift is not None else FakeDrift(),
                                no_ci=no_ci)


class TestDeployGateEvaluate:
    def test_all_green_passes(self):
        report = _evaluate(FakeGitHub(ci=("success", [], ["statuses: 1 green (gate)",
                                                          "check-runs: none"])),
                           _comments("go"))
        assert report.ok and not report.undecided and not report.reasons
        assert report.evidence  # every pass still carries the evidence lines for the card

    def test_refuses_without_go(self):
        report = _evaluate(FakeGitHub(), [])
        assert not report.ok and not report.undecided
        assert any("VERDICT" in r for r in report.reasons)

    def test_refuses_no_go(self):
        report = _evaluate(FakeGitHub(), _comments("no-go"))
        assert not report.ok
        assert any("no-go" in r for r in report.reasons)

    def test_refuses_stale_ci(self):
        gh = FakeGitHub(ci=("failure", ["ci/woodpecker/manual/gate", "rollback-plan"],
                            ["statuses: 0 of 2 green", "check-runs: none"]))
        report = _evaluate(gh, _comments("go"))
        assert not report.ok
        assert any("final head" in r and "rollback-plan" in r for r in report.reasons)

    def test_refuses_pending_ci(self):
        report = _evaluate(FakeGitHub(ci=("pending", [],
                                          ["statuses: none", "check-runs: 1 of 2 green"])),
                           _comments("go"))
        assert not report.ok
        assert any("pending" in r for r in report.reasons)

    def test_refuses_missing_rollback(self):
        gh = FakeGitHub(pr=_pull(BODY_MISSING))
        report = _evaluate(gh, _comments("go"))
        assert not report.ok
        assert any("Rollback" in r for r in report.reasons)

    def test_refuses_incomplete_irreversible_migration(self):
        gh = FakeGitHub(pr=_pull(BODY_IRREVERSIBLE_MISSING_FIELD))
        report = _evaluate(gh, _comments("go"))
        assert not report.ok
        assert any("Backup lands" in r for r in report.reasons)

    def test_accepts_complete_irreversible_migration(self):
        gh = FakeGitHub(pr=_pull(BODY_IRREVERSIBLE_OK))
        assert _evaluate(gh, _comments("go")).ok

    def test_refuses_closed_pr(self):
        gh = FakeGitHub(pr=_pull(BODY_OK, state="closed"))
        report = _evaluate(gh, _comments("go"))
        assert not report.ok
        assert any("not open" in r for r in report.reasons)

    def test_unreachable_github_is_undecided_not_pass(self):
        for boom in ("pr", "ci"):
            report = _evaluate(FakeGitHub(boom=boom), _comments("go"))
            assert not report.ok and report.undecided, boom

    def test_verdict_and_ci_failures_accumulate(self):
        gh = FakeGitHub(ci=("failure", ["rollback-plan"],
                            ["statuses: 1 of 2 green", "check-runs: none"]))
        report = _evaluate(gh, [])
        assert len(report.reasons) >= 2  # operator sees the full list, not one at a time

    def test_evidence_line_names_both_ci_sources(self):
        # Acceptance item (card t_1f62519a): the [gate] lines must show WHICH source
        # produced the verdict, so a pass on an Actions-only repo is auditable.
        gh = FakeGitHub(ci=("success", [],
                            ["statuses: none",
                             "check-runs: 2 green (pytest (3.11), pytest (3.12))"]))
        report = _evaluate(gh, _comments("go"))
        assert report.ok
        joined = " | ".join(report.evidence)
        assert "CI at " in joined and "statuses: none" in joined
        assert "check-runs: 2 green (pytest (3.11), pytest (3.12))" in joined


class TestNoCiRepoAttestation:
    """Card t_7c616cfd: on a repo listed in ``kanban.pr_hold.no_ci_repos`` the
    CI leg is the reviewer attestation at head — never silence, and the CI
    status read is not consulted at all (the repo no longer posts checks)."""

    def test_attestation_at_head_satisfies_the_ci_leg(self):
        gh = FakeGitHub(att=(True, ["attestation at head: principal-engineer names the head"]))
        report = _evaluate(gh, _comments("go"), no_ci=True)
        assert report.ok and not report.undecided and not report.reasons
        joined = " | ".join(report.evidence)
        assert "no_ci_repos" in joined and "attestation at head" in joined
        assert gh.att_calls == [(REPO, 134, SHA)]
        assert gh.ci_calls == []  # no status read at all on a no-CI repo

    def test_missing_attestation_refuses_never_passes_on_silence(self):
        gh = FakeGitHub(att=(False, ["attestation absent"]))
        report = _evaluate(gh, _comments("go"), no_ci=True)
        assert not report.ok and not report.undecided
        joined = " | ".join(report.reasons)
        assert "attestation" in joined and SHA[:10] in joined

    def test_unreadable_attestation_is_undecided_not_pass(self):
        gh = FakeGitHub(boom="att")
        report = _evaluate(gh, _comments("go"), no_ci=True)
        assert not report.ok and report.undecided

    def test_no_ci_flag_off_leaves_the_ci_leg_byte_identical(self):
        gh = FakeGitHub(ci=("pending", [], ["statuses: none", "check-runs: none"]))
        report = _evaluate(gh, _comments("go"))
        assert not report.ok
        assert gh.att_calls == []  # CI repos never consult the attestation lane
        assert gh.ci_calls == [(REPO, SHA)]

    def test_main_takes_the_list_from_config(self, monkeypatch):
        _set_no_ci(monkeypatch, REPO)
        gh = FakeGitHub(ci=("pending", [], ["statuses: none", "check-runs: none"]),
                        att=(True, ["attestation at head: attested"]))
        rc = deploy_gate.main(["--repo", REPO, "--pr", "134", "--task", "t_x",
                               "--repo-dir", "/repo"],
                              gh=gh, comments_fn=lambda board, task: _comments("go"),
                              drift_probe=FakeDrift())
        assert rc == deploy_gate.EXIT_GO
        assert gh.att_calls == [(REPO, 134, SHA)] and gh.ci_calls == []

    def test_main_default_config_keeps_ci_leg_in_force(self):
        gh = FakeGitHub(ci=("pending", [], ["statuses: none", "check-runs: none"]),
                        att=(True, ["attestation at head: attested"]))
        rc = deploy_gate.main(["--repo", REPO, "--pr", "134", "--task", "t_x",
                               "--repo-dir", "/repo"],
                              gh=gh, comments_fn=lambda board, task: _comments("go"),
                              drift_probe=FakeDrift())
        assert rc == deploy_gate.EXIT_REFUSED
        assert gh.att_calls == []


class TestMainDriftRule:
    """Rule 4 (card t_a4978d29): origin's base tip must be an ancestor of the PR head.

    Pure ancestry — the gate refuses whenever the freshly fetched base branch contains
    commits the reviewed head does not, no matter which files those commits touch.
    """

    def _drifted(self):
        return FakeDrift(verdict=deploy_gate.DriftVerdict(
            ancestor=False, main_tip=TIP, reviewed_base=MB))

    def test_passes_when_main_tip_is_ancestor(self):
        report = _evaluate(FakeGitHub(), _comments("go"))  # FakeDrift default: ancestor
        assert report.ok and not report.reasons
        joined = " | ".join(report.evidence)
        assert "is an ancestor of head" in joined  # the clean answer is evidence, not silence

    def test_refuses_when_main_drifted(self):
        report = _evaluate(FakeGitHub(), _comments("go"), drift=self._drifted())
        assert not report.ok and not report.undecided
        assert f"main drifted {MB}..{TIP} since review" in report.evidence
        joined = " | ".join(report.reasons)
        assert f"moved {MB}..{TIP} past the reviewed base" in joined
        assert "fresh review" in joined

    def test_probe_receives_pr_base_and_head(self):
        drift = FakeDrift()
        gh = FakeGitHub(pr=_pull(BODY_OK, base_ref="release/3.2"))
        _evaluate(gh, _comments("go"), drift=drift)
        assert drift.calls == [{"repo": REPO, "pr_number": 134,
                                "base_ref": "release/3.2", "head": SHA}]

    def test_unreadable_probe_is_undecided_not_pass(self):
        report = _evaluate(FakeGitHub(), _comments("go"), drift=FakeDrift(boom=True))
        assert not report.ok and report.undecided

    def test_drift_and_missing_rollback_accumulate(self):
        gh = FakeGitHub(pr=_pull(BODY_MISSING))
        report = _evaluate(gh, _comments("go"), drift=self._drifted())
        assert not report.ok and not report.undecided
        assert any("Rollback" in r for r in report.reasons)
        assert any("re-merge nobody reviewed" in r for r in report.reasons)


class TestDeployGateMain:
    def _run(self, gh, comments, drift=None):
        args = ["--repo", REPO, "--pr", "134", "--task", "t_x", "--repo-dir", "/repo"]
        return deploy_gate.main(args, gh=gh, comments_fn=lambda board, task: comments,
                                drift_probe=drift if drift is not None else FakeDrift())

    def test_exit_codes(self):
        assert self._run(FakeGitHub(), _comments("go")) == deploy_gate.EXIT_GO
        assert self._run(FakeGitHub(), []) == deploy_gate.EXIT_REFUSED
        assert self._run(FakeGitHub(boom="pr"), _comments("go")) == deploy_gate.EXIT_UNDECIDED

    def test_drift_refusal_exits_2_with_evidence_line(self, capsys):
        drifted = FakeDrift(verdict=deploy_gate.DriftVerdict(
            ancestor=False, main_tip=TIP, reviewed_base=MB))
        rc = self._run(FakeGitHub(), _comments("go"), drift=drifted)
        assert rc == deploy_gate.EXIT_REFUSED
        out = capsys.readouterr().out
        assert f"[gate] main drifted {MB}..{TIP} since review" in out
        assert "[gate] REFUSED: do not merge" in out

    def test_probe_failure_exits_3(self):
        assert self._run(FakeGitHub(), _comments("go"),
                         drift=FakeDrift(boom=True)) == deploy_gate.EXIT_UNDECIDED

    def test_board_read_failure_is_undecided(self):
        def boom(board, task):
            raise RuntimeError("board db locked")

        args = ["--repo", REPO, "--pr", "134", "--task", "t_x"]
        assert deploy_gate.main(args, gh=FakeGitHub(), comments_fn=boom) == \
            deploy_gate.EXIT_UNDECIDED


# --- completion-summary verdict lane (card t_fd733cdd: a summary-only GO must not stall) ---


@dataclass
class Run:
    """Stand-in for kanban_db.Run: the verdict lane reads .id, .profile and .summary;
    the signer-admissibility guard additionally reads .outcome (card t_35134d0b)."""

    id: int = 0
    profile: str | None = None
    summary: str | None = None
    outcome: str | None = None


GO_SUMMARY = "[principal-engineer] VERDICT: go\nround 1 approved; ship at this head"
NO_GO_SUMMARY = "[principal-engineer] VERDICT: no-go\nblocked on the drift probe"


def _task(result=None, runs=(), reviewer=None, implementer=None):
    return deploy_gate.TaskVerdictSources(result=result, runs=tuple(runs),
                                          recorded_reviewer=reviewer,
                                          recorded_implementer=implementer)


def _evaluate_task(gh, comments, task, drift=None):
    return deploy_gate.evaluate(repo=REPO, pr_number=134, task_id="t_x", profile=PROFILE,
                                gh=gh, comments=comments, task_sources=task,
                                drift=drift if drift is not None else FakeDrift())


class TestCompletionSummaryVerdictLane:
    """The decider seat's sanctioned transport is kanban_complete, not a comment.

    The gate therefore parses the task row too: the card's ``result`` field and the
    latest CLOSED run whose ``profile`` is the verdict profile (the run-row profile is
    the author test). Card t_23b58d2f stalled when the GO lived only in the completion
    summary; both lanes present and disagreeing must refuse, citing each verdict line
    and where it was found.
    """

    def test_comment_only_go_still_passes_with_lane_label(self):
        comments = [Comment(PROFILE, f"[{PROFILE}] VERDICT: go", id=6137)]
        report = _evaluate_task(FakeGitHub(), comments, _task())
        assert report.ok and not report.reasons
        assert ("card t_x: latest principal-engineer verdict = go "
                "(source: comment 6137)") in report.evidence

    def test_summary_only_go_passes(self):
        # The exact t_23b58d2f stall: review recorded via kanban_complete, zero comments.
        report = _evaluate_task(
            FakeGitHub(), [], _task(runs=[Run(id=42, profile=PROFILE, summary=GO_SUMMARY)]))
        assert report.ok and not report.reasons
        assert ("card t_x: latest principal-engineer verdict = go "
                "(source: completion summary)") in report.evidence

    def test_card_result_field_go_passes(self):
        report = _evaluate_task(FakeGitHub(), [], _task(result=GO_SUMMARY))
        assert report.ok

    def test_summary_only_no_go_refuses(self):
        report = _evaluate_task(
            FakeGitHub(), [], _task(runs=[Run(id=42, profile=PROFILE,
                                              summary=NO_GO_SUMMARY)]))
        assert not report.ok and not report.undecided
        assert not any("conflict" in r for r in report.reasons)
        assert any("the reviewer said stop" in r for r in report.reasons)

    def test_comment_go_vs_summary_no_go_refuses_citing_both(self):
        comments = [Comment(PROFILE, f"[{PROFILE}] VERDICT: go", id=6137)]
        report = _evaluate_task(
            FakeGitHub(), comments,
            _task(runs=[Run(id=42, profile=PROFILE, summary=NO_GO_SUMMARY)]))
        assert not report.ok and not report.undecided
        joined = " | ".join(report.reasons)
        assert "conflict" in joined
        assert "comment 6137" in joined and "run 42" in joined
        assert "'go'" in joined and "'no-go'" in joined
        assert f"[{PROFILE}] VERDICT: no-go" in joined  # the cited verdict lines
        # both lanes print as evidence, each labelled with its source
        assert any("(source: comment 6137)" in e for e in report.evidence)
        assert any("(source: completion summary)" in e for e in report.evidence)

    def test_summary_from_other_profile_is_ignored(self):
        runs = [
            Run(id=1, profile="ops", summary="[ops] VERDICT: go\nmerged by the deployer"),
            Run(id=2, profile=PROFILE, summary="[ops] VERDICT: go\nquoted another profile"),
        ]
        report = _evaluate_task(FakeGitHub(), [], _task(runs=runs))
        assert not report.ok
        assert report.evidence[0] == "card t_x: latest principal-engineer verdict = None"
        assert "conflict" not in " ".join(report.reasons)

    def test_latest_closed_run_of_profile_wins(self):
        runs = [Run(id=1, profile=PROFILE, summary=GO_SUMMARY),
                Run(id=2, profile=PROFILE, summary=NO_GO_SUMMARY)]
        report = _evaluate_task(FakeGitHub(), [], _task(runs=runs))
        assert not report.ok
        assert any("the reviewer said stop" in r for r in report.reasons)

    def test_result_field_vs_run_summary_conflict(self):
        report = _evaluate_task(
            FakeGitHub(), [],
            _task(result=GO_SUMMARY, runs=[Run(id=7, profile=PROFILE,
                                               summary=NO_GO_SUMMARY)]))
        assert not report.ok
        joined = " | ".join(report.reasons)
        assert "conflict" in joined and "result" in joined and "run 7" in joined

    def test_no_verdict_anywhere_keeps_the_legacy_refusal_wording(self):
        report = _evaluate_task(FakeGitHub(), [], _task())
        assert report.evidence[0] == "card t_x: latest principal-engineer verdict = None"
        assert report.reasons[0] == (
            "no `[...] VERDICT: go` line authored by `principal-engineer` on card t_x: "
            "the reviewer hand-off has not happened, so there is nothing to deploy")

    def test_evaluate_without_task_sources_still_works(self):
        report = _evaluate(FakeGitHub(), _comments("go"))  # default task_sources=None
        assert report.ok


class TestDeployGateMainSummaryLane:
    ARGS = ["--repo", REPO, "--pr", "134", "--task", "t_x", "--repo-dir", "/repo"]

    def _run(self, gh, comments, task):
        return deploy_gate.main(self.ARGS, gh=gh,
                                comments_fn=lambda board, task_id: comments,
                                task_fn=lambda board, task_id: task,
                                drift_probe=FakeDrift())

    def test_summary_only_go_exits_go(self, capsys):
        task = _task(runs=[Run(id=42, profile=PROFILE, summary=GO_SUMMARY)])
        assert self._run(FakeGitHub(), [], task) == deploy_gate.EXIT_GO
        assert "(source: completion summary)" in capsys.readouterr().out

    def test_summary_no_go_exits_refused(self):
        task = _task(runs=[Run(id=42, profile=PROFILE, summary=NO_GO_SUMMARY)])
        assert self._run(FakeGitHub(), [], task) == deploy_gate.EXIT_REFUSED

    def test_task_row_read_failure_is_undecided(self, capsys):
        def boom(board, task_id):
            raise RuntimeError("board db locked")

        rc = deploy_gate.main(self.ARGS, gh=FakeGitHub(),
                              comments_fn=lambda board, task_id: [],
                              task_fn=boom, drift_probe=FakeDrift())
        assert rc == deploy_gate.EXIT_UNDECIDED
        assert "cannot read card t_x" in capsys.readouterr().out


# --- actual-reviewer signer (card t_35134d0b: Evan ruled 2026-12-14 that ops reviews
#     changelog cards; the gate must accept the card's recorded reviewer, not only the
#     decider seat) --------------------------------------------------------------------

OPS_GO_COMMENT = "[ops] VERDICT: go — review per Evan's 2026-12-14 ruling; ship at this head"


class TestActualReviewerSigner:
    """Evan's ruling 2026-12-14 moved changelog-card review to ``ops``.

    Measured cost of the single-signer gate: t_5f739470 (2026-12-15) — ops's
    ``[ops] VERDICT: go`` could not pass the runbook-shaped gate and the card sat
    ~15 h until a FRESH principal-engineer run duplicated the sign-off; t_29cd7cd7 —
    merged only because the deployer improvised ``--reviewer-profile ops``, deviating
    from the literal runbook command (the deployer seat may not invent deploy steps).

    The board records the hand-off: ``request_review`` books ``reviewer`` on the
    ``review_requested`` event, and that profile is the card's actual reviewer. The
    verdict lane therefore signs for the default profile PLUS the recorded reviewer;
    disagreeing signers refuse, extending the two-lane conflict doctrine (t_fd733cdd).
    """

    def _evaluate_signers(self, gh, comments, task, extra):
        return deploy_gate.evaluate(repo=REPO, pr_number=134, task_id="t_x", profile=PROFILE,
                                    gh=gh, comments=comments, task_sources=task,
                                    extra_profiles=tuple(extra),
                                    drift=FakeDrift())

    def test_recorded_reviewer_comment_verdict_signs_the_gate(self):
        comments = [Comment("ops", OPS_GO_COMMENT, id=6673)]
        report = self._evaluate_signers(FakeGitHub(), comments, _task(reviewer="ops"), ("ops",))
        assert report.ok and not report.undecided and not report.reasons
        assert ("card t_x: latest ops verdict = go (source: comment 6673)"
                in report.evidence)
        assert any("signer set = principal-engineer, ops" in e
                   and "recorded reviewer 'ops'" in e for e in report.evidence)

    def test_signers_that_disagree_refuse_citing_each_author(self):
        comments = [Comment("ops", OPS_GO_COMMENT, id=6673),
                    Comment(PROFILE, f"[{PROFILE}] VERDICT: no-go hold the fold", id=6700)]
        report = self._evaluate_signers(FakeGitHub(), comments, _task(reviewer="ops"), ("ops",))
        assert not report.ok and not report.undecided
        joined = " | ".join(report.reasons)
        assert "conflict" in joined
        assert "comment 6673 by ops" in joined and "comment 6700 by principal-engineer" in joined

    def test_recorded_no_go_against_default_go_is_a_conflict(self):
        comments = [Comment("ops", "[ops] VERDICT: no-go the entry states a falsehood", id=6701),
                    Comment(PROFILE, f"[{PROFILE}] VERDICT: go", id=6673)]
        report = self._evaluate_signers(FakeGitHub(), comments, _task(reviewer="ops"), ("ops",))
        assert not report.ok
        joined = " | ".join(report.reasons)
        assert "conflict" in joined and "comment 6701 by ops" in joined

    def test_both_signers_go_passes_and_both_lanes_print(self):
        comments = [Comment("ops", OPS_GO_COMMENT, id=6673)]
        task = _task(reviewer="ops", runs=[Run(id=44, profile=PROFILE, summary=GO_SUMMARY)])
        report = self._evaluate_signers(FakeGitHub(), comments, task, ("ops",))
        assert report.ok and not report.reasons
        assert any("latest ops verdict = go" in e for e in report.evidence)
        assert any("latest principal-engineer verdict = go" in e for e in report.evidence)

    def test_default_signer_alone_still_signs_when_a_reviewer_is_recorded(self):
        # The t_5f739470 resolution shape must keep working: ops reviewed, a fresh
        # principal-engineer run signed the decider line, no ops VERDICT comment.
        task = _task(reviewer="ops", runs=[Run(id=45, profile=PROFILE, summary=GO_SUMMARY)])
        report = self._evaluate_signers(FakeGitHub(), [], task, ("ops",))
        assert report.ok and not report.reasons

    def test_no_verdict_from_either_signer_names_both(self):
        report = self._evaluate_signers(FakeGitHub(), [], _task(reviewer="ops"), ("ops",))
        assert not report.ok and not report.undecided
        assert report.evidence[0].startswith("card t_x: signer set = principal-engineer, ops")
        assert ("card t_x: latest principal-engineer verdict = None" in report.evidence
                and "card t_x: latest ops verdict = None" in report.evidence)
        joined = " | ".join(report.reasons)
        assert "`principal-engineer` or `ops`" in joined
        assert "recorded reviewer is 'ops'" in joined

    def test_unrecorded_ops_verdict_never_signs(self):
        # Regression guard for the security boundary: an author tag alone is not a
        # signer. Without a review_requested record naming ops, the gate keeps the
        # legacy single-signer refusal byte-for-byte.
        comments = [Comment("ops", OPS_GO_COMMENT, id=6673)]
        report = _evaluate_task(FakeGitHub(), comments, _task())
        assert not report.ok
        assert report.reasons[0] == (
            "no `[...] VERDICT: go` line authored by `principal-engineer` on card t_x: "
            "the reviewer hand-off has not happened, so there is nothing to deploy")

    def test_recorded_reviewer_equal_to_default_keeps_legacy_output(self):
        # Changelog cards still assigned to principal-engineer must not grow a
        # signer-set line: main() passes no extra signer, so output is byte-identical.
        comments = [Comment(PROFILE, f"[{PROFILE}] VERDICT: go", id=6137)]
        report = _evaluate_task(FakeGitHub(), comments, _task(reviewer=PROFILE))
        assert report.ok
        assert report.evidence[0] == (
            "card t_x: latest principal-engineer verdict = go (source: comment 6137)")
        assert not any("signer set" in e for e in report.evidence)


class TestActualReviewerSignerMain:
    ARGS = ["--repo", REPO, "--pr", "134", "--task", "t_x", "--repo-dir", "/repo"]

    def _run(self, gh, comments, task, extra_argv=()):
        return deploy_gate.main(self.ARGS + list(extra_argv), gh=gh,
                                comments_fn=lambda board, task_id: comments,
                                task_fn=lambda board, task_id: task,
                                drift_probe=FakeDrift())

    def test_recorded_reviewer_signs_without_any_flag(self, capsys):
        # The runbook command verbatim (no --reviewer-profile), ops-reviewed card:
        # this is exactly the t_5f739470 shape that refused for ~15 h. The stub
        # carries the implementer corroboration a real hand-off books whenever
        # actor != reviewer (round-2 guard, card t_35134d0b).
        comments = [Comment("ops", OPS_GO_COMMENT, id=6673)]
        rc = self._run(FakeGitHub(), comments,
                       _task(reviewer="ops", implementer="code-monkey"))
        assert rc == deploy_gate.EXIT_GO
        out = capsys.readouterr().out
        assert "[gate] card t_x: latest ops verdict = go (source: comment 6673)" in out
        assert "recorded reviewer 'ops'" in out
        assert "REJECTED as signer" not in out

    def test_explicit_flag_overrides_the_recorded_reviewer(self):
        # --reviewer-profile stays a full operator override: naming the default
        # profile here EXCLUDES the recorded ops signer, refusing like pre-fix bytes.
        comments = [Comment("ops", OPS_GO_COMMENT, id=6673)]
        rc = self._run(FakeGitHub(), comments, _task(reviewer="ops"),
                       ["--reviewer-profile", PROFILE])
        assert rc == deploy_gate.EXIT_REFUSED

    def test_default_profile_signs_with_a_recorded_other_reviewer(self, capsys):
        comments = [Comment(PROFILE, f"[{PROFILE}] VERDICT: go", id=6137)]
        rc = self._run(FakeGitHub(), comments, _task(reviewer="ops"))
        assert rc == deploy_gate.EXIT_GO
        assert "(source: comment 6137)" in capsys.readouterr().out


# --- signer admissibility guard (card t_35134d0b round 2, principal-engineer finding 1:
#     the extra signer came from a field the implementer itself controls, so an
#     implementer that named itself reviewer and posted its own VERDICT line reached
#     MERGE GO from the verbatim runbook command — measured 1 of 1 exploit runs rc=0).
#     Doctrine: an authority set must not be derivable from data the applicant controls. ---

SELF_GO_COMMENT = "[code-monkey] VERDICT: go self-approved by the implementer"


class TestSignerAdmissibilityGuard:
    """The recorded reviewer may only join the signer set when it is NOT the actor.

    Two facts can attribute the hand-off to an actor: a CLOSED run on this card
    with ``outcome == 'review_requested'`` (the transition closes the holding
    worker's run under the profile it claimed with), and a positively booked
    ``implementer`` on the latest hand-off payload (present exactly when the
    kernel saw actor != reviewer). A self-nomination — the recorded reviewer
    appearing among the actors — drops the extra signer and prints the rejection
    (never silence: ops must not read the refusal as "verdict missing"). A
    hand-off that attributes NO actor at all corroborates no reviewer either:
    ``request_review`` nulls the payload implementer exactly when
    implementer == reviewer, and a never-claimed hand-off books no real run, so
    an empty actor set means the applicant's word is the only evidence — fail
    closed to the default signer (the module doctrine: silence never substitutes).
    """

    ARGS = ["--repo", REPO, "--pr", "134", "--task", "t_x", "--repo-dir", "/repo"]

    def _run(self, gh, comments, task, extra_argv=()):
        return deploy_gate.main(self.ARGS + list(extra_argv), gh=gh,
                                comments_fn=lambda board, task_id: comments,
                                task_fn=lambda board, task_id: task,
                                drift_probe=FakeDrift())

    def test_self_nomination_via_handoff_run_refuses_and_names_the_rejection(self, capsys):
        # The holding-worker exploit: code-monkey's run closed the hand-off, then
        # code-monkey named itself reviewer and signed its own card.
        task = _task(reviewer="code-monkey",
                     runs=[Run(id=7, profile="code-monkey",
                               outcome="review_requested")])
        rc = self._run(FakeGitHub(), [Comment("code-monkey", SELF_GO_COMMENT, id=2)], task)
        assert rc == deploy_gate.EXIT_REFUSED
        out = capsys.readouterr().out
        assert ("recorded reviewer 'code-monkey' REJECTED as signer: it acted on "
                "this card as implementer") in out
        assert "no `[...] VERDICT: go` line authored by `principal-engineer`" in out
        assert "signer set = principal-engineer, code-monkey" not in out

    def test_self_nomination_without_any_actor_evidence_refuses(self, capsys):
        # The principal-engineer probe's exact World A: a never-claimed hand-off
        # books implementer=None (the kernel nulls it when actor == reviewer) and
        # no real run — nothing corroborates the reviewer as distinct from the
        # actor, so the record signs nothing.
        task = _task(reviewer="code-monkey")
        rc = self._run(FakeGitHub(), [Comment("code-monkey", SELF_GO_COMMENT, id=2)], task)
        assert rc == deploy_gate.EXIT_REFUSED
        out = capsys.readouterr().out
        assert "REJECTED as signer" in out
        assert "books no implementer" in out

    def test_corroborated_independent_reviewer_still_signs(self, capsys):
        # World B must keep working: the payload positively books implementer
        # 'code-monkey' next to reviewer 'ops' — that corroboration admits ops.
        task = _task(reviewer="ops", implementer="code-monkey")
        rc = self._run(FakeGitHub(), [Comment("ops", OPS_GO_COMMENT, id=3)], task)
        assert rc == deploy_gate.EXIT_GO
        out = capsys.readouterr().out
        assert "REJECTED as signer" not in out
        assert "signer set = principal-engineer, ops" in out

    def test_runs_leg_corroborates_an_independent_reviewer(self):
        # Re-review shapes: the hand-off run's profile (not the reviewer) names
        # the actor; a reviewer distinct from every actor is admitted.
        task = _task(reviewer="ops",
                     runs=[Run(id=7, profile="code-monkey",
                               outcome="review_requested")])
        rc = self._run(FakeGitHub(), [Comment("ops", OPS_GO_COMMENT, id=3)], task)
        assert rc == deploy_gate.EXIT_GO

    def test_actor_match_wins_over_other_corroboration(self):
        # If ANY actor leg names the recorded reviewer it is out, even when
        # another leg corroborates it (a re-routed hand-off cannot launder the
        # self-nomination).
        task = _task(reviewer="code-monkey", implementer="innocent",
                     runs=[Run(id=7, profile="code-monkey",
                               outcome="review_requested")])
        rc = self._run(FakeGitHub(), [Comment("code-monkey", SELF_GO_COMMENT, id=2)], task)
        assert rc == deploy_gate.EXIT_REFUSED

    def test_non_handoff_runs_never_make_a_profile_an_actor(self):
        # A reviewer's own review activity (claimed from review, completed with
        # the verdict) is NOT implementer activity; only 'review_requested'
        # closes count, and blank/malformed run rows are skipped, not guessed.
        task = _task(reviewer="ops", implementer="code-monkey", runs=[
            Run(id=8, profile="ops", outcome="completed", summary=GO_SUMMARY),
            Run(id=9, profile=None, outcome="review_requested"),
            Run(id=10, profile="  ", outcome="review_requested"),
        ])
        rc = self._run(FakeGitHub(), [Comment("ops", OPS_GO_COMMENT, id=3)], task)
        assert rc == deploy_gate.EXIT_GO

    def test_explicit_flag_stays_a_full_override_past_the_guard(self, capsys):
        # The operator override names exactly one signer and never consults the
        # hand-off record, so no rejection line may print and no refusal may
        # come from the guard leg.
        task = _task(reviewer="code-monkey",
                     runs=[Run(id=7, profile="code-monkey",
                               outcome="review_requested")])
        rc = self._run(FakeGitHub(), [Comment(PROFILE, f"[{PROFILE}] VERDICT: go", id=1)],
                       task, ["--reviewer-profile", PROFILE])
        assert rc == deploy_gate.EXIT_GO
        assert "REJECTED as signer" not in capsys.readouterr().out

    def test_legacy_no_handoff_record_is_untouched(self, capsys):
        # Cards with no review_requested record keep the legacy single-signer
        # output byte-for-byte: no guard line, legacy refusal wording.
        rc = self._run(FakeGitHub(), [], _task())
        assert rc == deploy_gate.EXIT_REFUSED
        out = capsys.readouterr().out
        assert "REJECTED as signer" not in out
        assert ("no `[...] VERDICT: go` line authored by `principal-engineer` on "
                "card t_x: the reviewer hand-off has not happened, so there is "
                "nothing to deploy") in out


class TestRecordedReviewerBoardRead:
    """``_board_task_verdicts`` must surface the hand-off record.

    These legs run against a scratch board in a hermetic temp home (the module's
    offline rule holds: no network, no live board file).
    """

    def _handoff_event(self, conn, task_id, payload_json, event_id):
        # Far-future created_at: list_events orders by created_at ASC, and the
        # real hand-off in these tests carries "now" — the synthetic record must
        # be unambiguously the NEWEST review_requested event.
        conn.execute(
            "INSERT INTO task_events (task_id, kind, payload, created_at) "
            "VALUES (?, 'review_requested', ?, ?)",
            (task_id, payload_json, 1799999999 + event_id),
        )
        conn.commit()

    def _review_handoff(self, conn, tid, reviewer):
        # The deliverable gate governs real hand-offs (it reads the card, not the
        # gate under test); satisfy it the documented way, then hand off.
        kb.add_comment(conn, tid, "fixture", "deliverable: none")
        assert kb.request_review(conn, tid, reviewer=reviewer)

    def test_request_review_record_is_surfaced(self, kanban_home):
        conn = kbc.connect()
        tid = kb.create_task(conn, title="Changelog entry: t_x", assignee="code-monkey")
        self._review_handoff(conn, tid, "ops")
        sources = deploy_gate._board_task_verdicts(None, tid)
        assert sources.recorded_reviewer == "ops"
        # The corroboration leg of the round-2 guard: a real hand-off with
        # actor != reviewer books the implementer positively.
        assert sources.recorded_implementer == "code-monkey"

    def test_no_handoff_reads_none(self, kanban_home):
        conn = kbc.connect()
        tid = kb.create_task(conn, title="plain card", assignee="code-monkey")
        assert deploy_gate._board_task_verdicts(None, tid).recorded_reviewer is None

    def test_latest_handoff_wins(self, kanban_home):
        conn = kbc.connect()
        tid = kb.create_task(conn, title="re-reviewed card", assignee="code-monkey")
        self._review_handoff(conn, tid, "ops")
        self._handoff_event(conn, tid, json.dumps({"reviewer": PROFILE}), 2)
        assert deploy_gate._board_task_verdicts(None, tid).recorded_reviewer == PROFILE

    def test_malformed_latest_payload_reads_none(self, kanban_home):
        # A broken newest record falls back to the legacy single signer — the gate
        # never digs an older hand-off out of the pile to widen the signer set.
        conn = kbc.connect()
        tid = kb.create_task(conn, title="broken record", assignee="code-monkey")
        self._handoff_event(conn, tid, json.dumps({"reviewer": 42}), 1)
        assert deploy_gate._board_task_verdicts(None, tid).recorded_reviewer is None

    def test_blank_reviewer_reads_none(self, kanban_home):
        conn = kbc.connect()
        tid = kb.create_task(conn, title="blank record", assignee="code-monkey")
        self._handoff_event(conn, tid, json.dumps({"reviewer": "  "}), 1)
        assert deploy_gate._board_task_verdicts(None, tid).recorded_reviewer is None

    # --- round-2 (principal-engineer finding 1): the guard must be pinned on the
    #     REAL hand-off path. A hand-built payload cannot express the nulling trap:
    #     request_review sets payload implementer=None exactly when the actor named
    #     itself reviewer, so the run rows are the actor authority there. ---

    def _claim(self, conn, tid):
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None and claimed.current_run_id is not None
        return claimed.current_run_id

    def _gate(self, tid):
        # The runbook command against this scratch board: the module's own board
        # readers, fake GitHub, fake drift. Only the verdict leg is under test.
        from unittest import mock

        with mock.patch.object(pr_pipeline, "is_no_ci_repo", lambda repo: False):
            return deploy_gate.main(
                ["--repo", REPO, "--pr", "134", "--task", tid, "--repo-dir", "/repo"],
                gh=FakeGitHub(), drift_probe=FakeDrift())

    def test_real_handoff_self_nomination_while_holding_refuses(self, kanban_home, capsys):
        conn = kbc.connect()
        tid = kb.create_task(conn, title="changelog entry", assignee="code-monkey")
        run_id = self._claim(conn, tid)
        kb.add_comment(conn, tid, "fixture", "deliverable: none")
        assert kb.request_review(conn, tid, reviewer="code-monkey",
                                 expected_run_id=run_id)
        # The nulling trap, pinned: the payload CANNOT answer who acted.
        booked = [e.payload or {} for e in kb.list_events(conn, tid)
                  if e.kind == "review_requested"][-1]
        assert booked["implementer"] is None and booked["reviewer"] == "code-monkey"
        task = deploy_gate._board_task_verdicts(None, tid)
        actors = [r for r in task.runs if r.outcome == "review_requested"]
        assert [a.profile for a in actors] == ["code-monkey"]  # the run-row authority
        kb.add_comment(conn, tid, "code-monkey", SELF_GO_COMMENT)
        conn.close()
        assert self._gate(tid) == deploy_gate.EXIT_REFUSED
        out = capsys.readouterr().out
        assert ("recorded reviewer 'code-monkey' REJECTED as signer: it acted on "
                "this card as implementer") in out
        assert "signer set = principal-engineer, code-monkey" not in out

    def test_real_handoff_never_claimed_self_nomination_refuses(self, kanban_home, capsys):
        # The principal-engineer probe's World A verbatim (force=True hand-off on
        # an unclaimed card + self-authored GO): must refuse, not reach MERGE GO.
        conn = kbc.connect()
        tid = kb.create_task(conn, title="probe A", assignee="code-monkey")
        kb.add_comment(conn, tid, "fixture", "deliverable: none")
        assert kb.request_review(conn, tid, reviewer="code-monkey", force=True)
        booked = [e.payload or {} for e in kb.list_events(conn, tid)
                  if e.kind == "review_requested"][-1]
        assert booked["implementer"] is None and booked["reviewer"] == "code-monkey"
        kb.add_comment(conn, tid, "code-monkey", SELF_GO_COMMENT)
        conn.close()
        assert self._gate(tid) == deploy_gate.EXIT_REFUSED
        out = capsys.readouterr().out
        assert "REJECTED as signer" in out and "books no implementer" in out

    def test_real_handoff_ops_review_signs_the_gate(self, kanban_home, capsys):
        conn = kbc.connect()
        tid = kb.create_task(conn, title="changelog entry for ops", assignee="code-monkey")
        run_id = self._claim(conn, tid)
        kb.add_comment(conn, tid, "fixture", "deliverable: none")
        assert kb.request_review(conn, tid, reviewer="ops", expected_run_id=run_id)
        task = deploy_gate._board_task_verdicts(None, tid)
        assert task.recorded_implementer == "code-monkey"  # corroboration is booked
        kb.add_comment(conn, tid, "ops", OPS_GO_COMMENT)
        conn.close()
        assert self._gate(tid) == deploy_gate.EXIT_GO
        out = capsys.readouterr().out
        assert "REJECTED as signer" not in out
        assert "signer set = principal-engineer, ops" in out


# --- MainDriftProbe: the merge-time git ancestry probe (card t_a4978d29) ------------------


@dataclass
class Proc:
    """subprocess.CompletedProcess stand-in for scripted git runs."""

    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


ORIGIN_URL = "git@github.com:elight/hermes-agent.git\n"
GIT_BIN = shutil.which("git") or "git"  # the class skipif guards real use; the `or` types it


def _scripted_probe(results, *, repo_dir="/repo"):
    """``MainDriftProbe`` whose git replays ``results`` (``Proc``, or an Exception to
    raise) in call order. Returns ``(probe, calls)`` recording ``(argv, kwargs)``."""
    remaining = list(results)
    calls = []

    def run(argv, **kwargs):
        calls.append((list(argv), kwargs))
        if not remaining:
            raise AssertionError(f"git called past the scripted results: {argv}")
        item = remaining.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return deploy_gate.MainDriftProbe(repo_dir=repo_dir, run=run), calls


def _green_git(drifted: bool = False):
    """Script for one full probe call: origin url, fetch, two rev-parses,
    ``merge-base --is-ancestor``, ``merge-base``."""
    return [
        Proc(0, ORIGIN_URL),
        Proc(0),
        Proc(0, TIP + "\n"),
        Proc(0, SHA + "\n"),
        Proc(1 if drifted else 0),
        Proc(0, (MB if drifted else TIP) + "\n"),
    ]


class TestMainDriftProbeScripted:
    def test_clean_probe_sequence_and_verdict(self):
        probe, calls = _scripted_probe(_green_git())
        verdict = probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)
        assert verdict.ancestor and verdict.main_tip == TIP and verdict.reviewed_base == TIP
        # argv layout: ["git", "-C", <dir>, <subcommand>, ...] — the identity read must
        # be plumbing `config --get`, not `remote get-url` (which applies insteadOf).
        assert [c[0][3] for c in calls] == ["config", "fetch", "rev-parse", "rev-parse",
                                            "merge-base", "merge-base"]

    def test_fetch_refspecs_are_pinned(self):
        # The /pulls-vs-/pull-requests lesson, applied to git: the exact refspec spelling
        # is load-bearing. +refs/heads/<base> refreshes the base tip (a stale LOCAL
        # refs/remotes/origin/main is exactly the lie this probe exists to catch);
        # refs/pull/<n>/head fetches the exact reviewed head, fork PRs included;
        # refs/gate/* confines every ref the probe writes away from real refs.
        probe, calls = _scripted_probe(_green_git())
        probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)
        assert calls[1][0] == ["git", "-C", "/repo", "fetch", "--quiet", "origin",
                               "+refs/heads/main:refs/gate/base",
                               "+refs/pull/134/head:refs/gate/pr-head"]

    def test_every_git_is_devnull_timeout_and_explicit_encoding(self):
        probe, calls = _scripted_probe(_green_git())
        probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)
        assert calls  # sanity: the script really ran
        for _, kwargs in calls:
            assert kwargs["stdin"] is subprocess.DEVNULL
            assert kwargs["encoding"] == "utf-8"
            assert kwargs["timeout"] > 0  # a hung git must never hang the gate

    def test_drift_sequence_answers_not_ancestor(self):
        probe, _ = _scripted_probe(_green_git(drifted=True))
        verdict = probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)
        assert not verdict.ancestor
        assert verdict.main_tip == TIP and verdict.reviewed_base == MB

    def test_wrong_checkout_refuses_before_any_fetch(self):
        probe, calls = _scripted_probe([Proc(0, "git@github.com:evil/other.git\n")])
        with pytest.raises(PipelineError, match="not elight/hermes-agent"):
            probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)
        assert len(calls) == 1  # the wrong main is never even fetched, let alone judged

    def test_non_github_origin_refuses(self):
        probe, _ = _scripted_probe([Proc(0, "/srv/some/other/tree\n")])
        with pytest.raises(PipelineError, match="no GitHub origin"):
            probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)

    def test_head_moved_during_run_is_undecided_not_drift(self):
        results = [Proc(0, ORIGIN_URL), Proc(0), Proc(0, TIP + "\n"), Proc(0, "e" * 40 + "\n")]
        probe, calls = _scripted_probe(results)
        with pytest.raises(PipelineError, match="head moved"):
            probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)
        assert len(calls) == 4  # no ancestry verdict about a head that no longer exists

    def test_fetch_failure_is_pipeline_error(self):
        probe, _ = _scripted_probe([Proc(0, ORIGIN_URL), Proc(128, "", "fetch-pack: died")])
        with pytest.raises(PipelineError, match="exited 128 in '/repo': fetch-pack: died"):
            probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)

    def test_unusable_base_ref_refuses_before_any_git(self):
        for bad in ("", "feature..main", "/leading-slash", "-rf"):
            probe, calls = _scripted_probe(_green_git())
            with pytest.raises(PipelineError, match="not a usable branch name"):
                probe.probe(repo=REPO, pr_number=134, base_ref=bad, head=SHA)
            assert calls == []

    def test_malformed_head_sha_refuses_before_any_git(self):
        probe, calls = _scripted_probe(_green_git())
        with pytest.raises(PipelineError, match="not a commit sha"):
            probe.probe(repo=REPO, pr_number=134, base_ref="main", head="https://evil.example")
        assert calls == []

    def test_git_that_cannot_run_is_pipeline_error(self):
        probe, _ = _scripted_probe([OSError("No such file or directory: 'git'")])
        with pytest.raises(PipelineError, match="failed to run"):
            probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)

    def test_unrelated_histories_refuse(self):
        # bare `merge-base` exits 1 when the histories share nothing: nothing may be
        # concluded about a merge product between unrelated roots.
        results = [Proc(0, ORIGIN_URL), Proc(0), Proc(0, TIP + "\n"), Proc(0, SHA + "\n"),
                   Proc(1), Proc(1, "", "no merge base")]
        probe, _ = _scripted_probe(results)
        with pytest.raises(PipelineError, match="merge-base"):
            probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
class TestMainDriftProbeRealGit:
    """End-to-end against a real local git repo — the non-vacuity proof for the command
    shapes: the fetch really updates ``refs/gate/*`` from origin (not from the stale
    local remote-tracking ref), ancestry really answers, and a folded branch really
    passes. Fully offline: 'origin' is a local bare repo reached via url.insteadOf, and
    the checkout carries a GitHub-shaped origin URL so the slug guard runs too."""

    def _git(self, cwd, *args):
        proc = subprocess.run(
            [GIT_BIN, "-C", str(cwd), *args], capture_output=True,
            text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
            check=False)
        assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr.strip()}"
        return proc.stdout.strip()

    def _commit(self, cwd, name, text):
        (Path(cwd) / name).write_text(text, encoding="utf-8")
        ident = ("-c", "user.name=gate-test", "-c", "user.email=gate@test.invalid",
                 "-c", "commit.gpgsign=false")
        self._git(cwd, *ident, "add", "--", name)
        self._git(cwd, *ident, "commit", "-m", name)
        return self._git(cwd, "rev-parse", "HEAD")

    def _clone(self, url, dest):
        subprocess.run([GIT_BIN, "clone", str(url), str(dest)],
                       capture_output=True, text=True, encoding="utf-8",
                       stdin=subprocess.DEVNULL, check=True)

    def _scene(self, tmp_path):
        """main at C; PR branch (refs/pull/134/head) at B, forked at A — one drifted."""
        origin = tmp_path / "origin.git"
        subprocess.run([GIT_BIN, "init", "--bare", "--initial-branch=main",
                        str(origin)], capture_output=True, text=True, encoding="utf-8",
                       stdin=subprocess.DEVNULL, check=True)
        seed = tmp_path / "seed"
        self._clone(origin, seed)
        sha_a = self._commit(seed, "base.txt", "A\n")
        self._git(seed, "push", "origin", "main")
        work = tmp_path / "work"
        self._clone(origin, work)
        self._git(work, "checkout", "-b", "feature")
        sha_b = self._commit(work, "feature.txt", "B\n")
        self._git(work, "push", "origin", "HEAD:refs/pull/134/head")
        # main moves PAST the branch point on origin while work stays unfetched:
        # work's refs/remotes/origin/main is stale at A — reading it would GO, the
        # fresh fetch finds C — reading truth refuses. That difference IS the rule.
        sha_c = self._commit(seed, "later.txt", "C\n")
        self._git(seed, "push", "origin", "main")
        self._git(work, "config", f"url.{origin}.insteadOf", ORIGIN_URL.strip())
        self._git(work, "remote", "set-url", "origin", ORIGIN_URL.strip())
        return work, {"a": sha_a, "b": sha_b, "c": sha_c}

    def test_branch_behind_main_is_drift(self, tmp_path):
        work, shas = self._scene(tmp_path)
        # Before the probe, the checkout's remote-tracking ref sits stale at A: reading
        # local state would say main has not moved. The probe fetches instead.
        assert self._git(work, "rev-parse", "refs/remotes/origin/main") == shas["a"]
        probe = deploy_gate.MainDriftProbe(repo_dir=str(work))
        verdict = probe.probe(repo=REPO, pr_number=134, base_ref="main", head=shas["b"])
        assert not verdict.ancestor
        assert verdict.main_tip == shas["c"]       # fresh from origin, not the stale ref
        assert verdict.reviewed_base == shas["a"]  # where the branch left main
        # The fetch really talked to origin (git's opportunistic update included):
        # the answer came from the remote, not the checkout's stale local state.
        assert self._git(work, "rev-parse", "refs/gate/base") == shas["c"]
        assert self._git(work, "rev-parse", "refs/remotes/origin/main") == shas["c"]

    def test_branch_with_main_folded_passes(self, tmp_path):
        work, shas = self._scene(tmp_path)
        probe = deploy_gate.MainDriftProbe(repo_dir=str(work))
        first = probe.probe(repo=REPO, pr_number=134, base_ref="main", head=shas["b"])
        assert not first.ancestor  # the scene really is drifted before the fold
        ident = ("-c", "user.name=gate-test", "-c", "user.email=gate@test.invalid",
                 "-c", "commit.gpgsign=false")
        self._git(work, "fetch", "origin", "+refs/heads/main:refs/remotes/origin/main")
        self._git(work, *ident, "merge", "--no-edit", "refs/remotes/origin/main")
        sha_m = self._git(work, "rev-parse", "HEAD")
        self._git(work, "push", "origin", "+HEAD:refs/pull/134/head")
        verdict = probe.probe(repo=REPO, pr_number=134, base_ref="main", head=sha_m)
        assert verdict.ancestor and verdict.main_tip == shas["c"]
        # folded branch: merge-base(main_tip, head) == main_tip itself
        assert verdict.reviewed_base == shas["c"]


# --- CI step ---------------------------------------------------------------------------------


class TestCheckPrRollback:
    def _import_step(self):
        import importlib.util
        from pathlib import Path

        repo = Path(deploy_gate.__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location(
            "check_pr_rollback", repo / "scripts" / "check_pr_rollback.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_passes_compliant_pr(self, capsys):
        step = self._import_step()
        rc = step.main(["--repo", REPO, "--sha", SHA], gh=FakeGitHub(), env={})
        assert rc == 0
        assert "carries a concrete ## Rollback plan" in capsys.readouterr().out

    def test_fails_pr_without_rollback(self, capsys):
        step = self._import_step()
        gh = FakeGitHub(pr=_pull(BODY_MISSING))
        assert step.main(["--repo", REPO, "--sha", SHA], gh=gh, env={}) == 1
        assert "FAIL" in capsys.readouterr().out

    def test_non_pr_build_passes(self, capsys):
        step = self._import_step()
        gh = FakeGitHub(pr=_pull(BODY_OK, state="closed"))  # merged: no open PR at sha
        assert step.main(["--repo", REPO, "--sha", SHA], gh=gh, env={}) == 0
        assert "not a PR build" in capsys.readouterr().out

    def test_lookup_failure_fails_closed(self, capsys):
        step = self._import_step()
        gh = FakeGitHub(boom="prs")
        assert step.main(["--repo", REPO, "--sha", SHA], gh=gh, env={}) == 1
        assert "FATAL" in capsys.readouterr().out

    def test_manual_event_without_pr_number_finds_pr_by_commit(self):
        step = self._import_step()
        # CI_PULL_REQUEST empty (poller-triggered manual build) must not skip the gate.
        rc = step.main(["--repo", REPO, "--sha", SHA], gh=FakeGitHub(),
                       env={"CI_PULL_REQUEST": ""})
        assert rc == 0


class TestGhCliTokenFallback:
    """t_bc8e2598: a daemon with no GH_TOKEN export must read private repos through
    the gh CLI login, once per TTL window, fail-soft on every gh failure.

    The gateway dispatch tick carries no token export and no injected env; the
    unauthenticated read of a PRIVATE repo answered 404 and the PR-hold cache held
    healthy cards UNREADABLE for hours (their reason lines blamed the PR). The
    fallback asks ``gh auth token``; an INJECTED env mapping is the caller's
    contract and must never shell out (CI steps, these tests, explicit gate envs).
    """

    @staticmethod
    def _stub_gh(monkeypatch, *, which: str | None = "/usr/bin/gh",
                 stdout="gho_ambient\n", rc=0, raises=None):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), kwargs))
            if raises is not None:
                raise raises
            return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr="")

        monkeypatch.setattr(pr_pipeline.shutil, "which", lambda name: which)
        monkeypatch.setattr(pr_pipeline.subprocess, "run", fake_run)
        monkeypatch.setattr(pr_pipeline, "_gh_cli_token_cache", None)
        # Hermetic: an ambient token in the test process would mask the fallback.
        # Callers that WANT a token setenv after this stub.
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        return calls

    @staticmethod
    def _read(env):
        """One pull_request through a header-capturing opener; returns the header."""
        seen = {}

        def opener(request, timeout):
            seen["auth"] = request.get_header("Authorization")
            return FakeResponse(b"{}")

        pr_pipeline.GitHub(env=env, opener=opener, sleep=lambda s: None).pull_request(REPO, 1)
        return seen["auth"]

    def test_env_token_wins_and_nothing_shells_out(self, monkeypatch):
        calls = self._stub_gh(monkeypatch)
        monkeypatch.setenv("GH_TOKEN", "t-env")
        assert self._read(os.environ) == "Bearer t-env"
        assert calls == []

    def test_ambient_env_asks_the_gh_cli(self, monkeypatch):
        calls = self._stub_gh(monkeypatch)
        assert self._read(os.environ) == "Bearer gho_ambient"
        assert calls[0][0] == ["/usr/bin/gh", "auth", "token"]
        assert calls[0][1]["stdin"] is subprocess.DEVNULL  # check_subprocess_stdin law

    def test_second_read_served_from_the_ttl_cache(self, monkeypatch):
        calls = self._stub_gh(monkeypatch)
        assert self._read(os.environ) == "Bearer gho_ambient"
        assert self._read(os.environ) == "Bearer gho_ambient"
        assert len(calls) == 1

    def test_stale_cache_refetches(self, monkeypatch):
        calls = self._stub_gh(monkeypatch)
        monkeypatch.setattr(pr_pipeline, "_gh_cli_token_cache",
                            (pr_pipeline.time.monotonic() - 10 * 3600, "gho_stale"))
        assert self._read(os.environ) == "Bearer gho_ambient"
        assert len(calls) == 1

    def test_gh_absent_means_unauthenticated_not_an_error(self, monkeypatch):
        calls = self._stub_gh(monkeypatch, which=None)
        assert self._read(os.environ) is None
        assert calls == []

    def test_gh_failure_is_cached_as_unauthenticated(self, monkeypatch):
        calls = self._stub_gh(monkeypatch, raises=OSError("gh hung up"))
        assert self._read(os.environ) is None
        assert self._read(os.environ) is None  # the failure is cached
        assert len(calls) == 1

    def test_injected_env_never_shells_out(self, monkeypatch):
        calls = self._stub_gh(monkeypatch)
        assert self._read({}) is None
        assert calls == []

    def test_unauthenticated_keeps_its_old_answer_for_logged_out_gh(self, monkeypatch):
        # rc != 0 is gh's "not logged in" shape (exit 4): unauthenticated, cached.
        calls = self._stub_gh(monkeypatch, stdout="", rc=4)
        assert self._read(os.environ) is None
        assert self._read(os.environ) is None
        assert len(calls) == 1
