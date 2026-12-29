# house: t_92a20bb1 — kanban.pr_hold ship policy resolves at the BASE home; a profile seat must never re-lane a PR
"""Base-home authority for the ``kanban.pr_hold`` ship policy (card t_92a20bb1).

Measured on the PR #427 deploy leg (2026-12-15): with
``HERMES_HOME=<root>/profiles/ops`` the profile-scoped ``load_config()`` read
behind ``pr_pipeline.no_ci_repos()`` answered the empty list while the base
home's ``config.yaml`` listed ``elight/hermes-agent`` — so the same PR head was
attestation-gated from one seat and CI-gated from another. The house answer is
the ``reviewer_roles`` doctrine: board-wide ship policy (the whole
``kanban.pr_hold`` block) resolves at the BASE home via
``hermes_constants.get_default_hermes_root()``; profile homes never
contribute. These tests run the chain — ``no_ci_repos()``, the ``deploy_gate``
lane choice through ``main()``, and the dispatcher hold settings — under a
real base/profile home split.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_cli import deploy_gate, pr_pipeline
from hermes_cli.kanban_db_dispatch import pr_hold
from hermes_cli.pr_pipeline import PipelineError

REPO = "elight/hermes-agent"
SHA = "a" * 40
PROFILE = "principal-engineer"

# The base home lists the repo (the fleet's live base-home value).
BASE_LISTED = """\
kanban:
  pr_hold:
    no_ci_repos:
      - elight/hermes-agent
"""

# A seat config that does NOT carry the key — the exact PR #427 shape: the
# profile home is a normal Hermes config with its own unrelated settings.
SEAT_SILENT = """\
kanban:
  auto_decompose: false
"""

# A seat config that lists a DIFFERENT repo — the seat must not widen the list.
SEAT_WIDENING = """\
kanban:
  pr_hold:
    no_ci_repos:
      - acme/seat-only
"""

SETTINGS_BASE = """\
kanban:
  pr_hold:
    route_after_s: 111
    escalate_after_s: 222
    reviewer: base-seat
"""

SETTINGS_SEAT = """\
kanban:
  pr_hold:
    route_after_s: 999
    reviewer: seat-seat
"""


def _seat_home_split(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                     *, base_cfg: str | None, profile_cfg: str | None) -> Path:
    """Materialise ``<tmp>/.hermes`` (base home) plus a ``profiles/ops`` seat and
    launch this process from the seat, like an ops-worker deploy leg does.

    ``Path.home`` is the sanctioned home-isolation seam (the platform default
    home derives from it); ``HERMES_HOME`` points at the profile dir so
    ``get_default_hermes_root()`` must climb back to the base home itself.
    """
    root = tmp_path / ".hermes"
    seat = root / "profiles" / "ops"
    seat.mkdir(parents=True)
    if base_cfg is not None:
        (root / "config.yaml").write_text(base_cfg, encoding="utf-8")
    if profile_cfg is not None:
        (seat / "config.yaml").write_text(profile_cfg, encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(seat))
    return seat


# --- deploy_gate stand-ins (same shapes as tests/hermes_cli/test_deploy_pipeline_gates.py) ---


@dataclass
class Comment:
    """Stand-in for kanban_db.Comment: the verdict lane reads .author, .body and .id."""

    author: str
    body: str
    id: int = 0


BODY_OK = """\
## Summary
Adds the deployer gate.

## Rollback
- `git revert <merge-sha>` on main and push
- ops redeploys main and re-runs the version check
"""

# The post-exit silence that replaced per-PR CI: no statuses, no check-runs.
SILENT_CI = ("pending", [], ["statuses: none", "check-runs: none"])


class FakeGitHub:
    def __init__(self, *, ci=None, att=None):
        self._ci = ci if ci is not None else SILENT_CI
        self._att = att if att is not None else (True, ["attestation at head: attested"])
        self.ci_calls: list = []
        self.att_calls: list = []

    def pull_request(self, repo, number):
        return {"number": 134, "state": "open", "body": BODY_OK, "head": {"sha": SHA},
                "base": {"ref": "main", "repo": {"full_name": REPO}}}

    def ci_state_at_head(self, repo, sha):
        self.ci_calls.append((repo, sha))
        return self._ci

    def attestation_at_head(self, repo, number, head_sha):
        self.att_calls.append((repo, number, head_sha))
        return self._att


class FakeDrift:
    def probe(self, *, repo, pr_number, base_ref, head):
        return deploy_gate.DriftVerdict(ancestor=True, main_tip=SHA, reviewed_base=SHA)


def _comments(*verdicts: str) -> list[Comment]:
    return [Comment(PROFILE, f"[{PROFILE}] VERDICT: {v}") for v in verdicts]


def _run_gate() -> tuple[int, FakeGitHub]:
    """Fire the real gate CLI from this seat home, board reads faked out so no
    test ever touches a board DB."""
    gh = FakeGitHub()
    rc = deploy_gate.main(
        ["--repo", REPO, "--pr", "134", "--task", "t_x", "--repo-dir", "/repo"],
        gh=gh,
        comments_fn=lambda board, task: _comments("go"),
        task_fn=lambda board, task: deploy_gate.TaskVerdictSources(result=None, runs=()),
        drift_probe=FakeDrift())
    return rc, gh


# --- the config read itself ------------------------------------------------------------------


def test_no_ci_repos_answers_from_the_base_home_under_a_profile_seat(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The card's repro: gate fired from ``HERMES_HOME=<root>/profiles/ops``
    with the seat config lacking the key must still see the base home's list."""
    _seat_home_split(tmp_path, monkeypatch, base_cfg=BASE_LISTED, profile_cfg=SEAT_SILENT)
    assert pr_pipeline.no_ci_repos() == frozenset({REPO})
    assert pr_pipeline.is_no_ci_repo("elight/hermes-agent") is True
    assert pr_pipeline.is_no_ci_repo("elight/llmbox") is False


def test_profile_home_cannot_widen_or_replace_the_list(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One authority, no merges: a seat listing other repos changes nothing —
    merging seat copies is what re-opened the seat-divergence door."""
    _seat_home_split(tmp_path, monkeypatch, base_cfg=BASE_LISTED, profile_cfg=SEAT_WIDENING)
    assert pr_pipeline.no_ci_repos() == frozenset({REPO})


def test_no_base_policy_keeps_the_fail_closed_ci_lane_even_if_the_seat_lists(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With no base-home config at all the answer is the empty set — silence
    (and any seat's wishful list) never opens the attestation lane."""
    _seat_home_split(tmp_path, monkeypatch, base_cfg=None, profile_cfg=SEAT_WIDENING)
    assert pr_pipeline.no_ci_repos() == frozenset()
    assert pr_pipeline.is_no_ci_repo("acme/seat-only") is False


# --- the gate lane through main() ------------------------------------------------------------


def test_deploy_gate_from_a_profile_seat_takes_the_attestation_lane(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    """PR #427's exact failure, pinned: seat home + silent CI + attestation at
    head must reach MERGE GO through the attestation lane — the per-PR CI
    status must not even be consulted."""
    _seat_home_split(tmp_path, monkeypatch, base_cfg=BASE_LISTED, profile_cfg=SEAT_SILENT)
    gh = FakeGitHub(ci=SILENT_CI, att=(True, ["attestation at head: names the head"]))
    rc = deploy_gate.main(
        ["--repo", REPO, "--pr", "134", "--task", "t_x", "--repo-dir", "/repo"],
        gh=gh,
        comments_fn=lambda board, task: _comments("go"),
        task_fn=lambda board, task: deploy_gate.TaskVerdictSources(result=None, runs=()),
        drift_probe=FakeDrift())
    out = capsys.readouterr().out
    assert rc == deploy_gate.EXIT_GO, out
    assert gh.att_calls == [(REPO, 134, SHA)]
    assert gh.ci_calls == []
    assert "no_ci_repos" in out


def test_deploy_gate_refuses_on_missing_attestation_not_on_dead_ci(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reverse shape from the card: a listed repo whose CI reads silent (it
    posts nothing) must refuse for the missing ATTESTATION — never land on the
    dead per-PR CI leg, whose refusal text sends ops to chase a phantom build."""
    _seat_home_split(tmp_path, monkeypatch, base_cfg=BASE_LISTED, profile_cfg=SEAT_SILENT)
    gh = FakeGitHub(ci=SILENT_CI, att=(False, ["attestation absent"]))
    rc = deploy_gate.main(
        ["--repo", REPO, "--pr", "134", "--task", "t_x", "--repo-dir", "/repo"],
        gh=gh,
        comments_fn=lambda board, task: _comments("go"),
        task_fn=lambda board, task: deploy_gate.TaskVerdictSources(result=None, runs=()),
        drift_probe=FakeDrift())
    assert rc == deploy_gate.EXIT_REFUSED
    assert gh.ci_calls == []  # the dead CI lane was never entered
    assert gh.att_calls == [(REPO, 134, SHA)]


# --- the dispatcher hold settings ride the same seam ------------------------------------------


def test_hold_settings_resolve_at_the_base_home(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole ``kanban.pr_hold`` block is board policy: the hold clocks and
    the reviewer seat a dispatcher fires on are the base home's, not whatever
    the gateway seat's copy happens to carry."""
    _seat_home_split(tmp_path, monkeypatch, base_cfg=SETTINGS_BASE, profile_cfg=SETTINGS_SEAT)
    settings = pr_hold._settings()
    assert settings.route_after_s == 111
    assert settings.escalate_after_s == 222
    assert settings.reviewer == "base-seat"


def test_hold_defaults_survive_a_missing_base_config(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail-soft unchanged: no base config -> documented defaults, no raise."""
    _seat_home_split(tmp_path, monkeypatch, base_cfg=None, profile_cfg=SETTINGS_SEAT)
    settings = pr_hold._settings()
    assert settings.route_after_s == pr_hold.DEFAULT_ROUTE_AFTER_S
    assert settings.reviewer == pr_hold.DEFAULT_REVIEWER
