"""scripts/ci/check_woodpecker_wiring.py: the shipped Woodpecker wiring is pinned, and every
drift of it is proven to bite (card t_14b4e73d, decision from t_dc7f28e3).

The repo's whole CI contract lives in two YAML files, and history says they break silently:
the GH_TOKEN from_secret going missing killed pipelines 273/276/277/280/284/307 on a 403
coin flip; shallow-clone defaults killed build 1; a deleted step keeps its `# house:` comment
alive so the text-level drift guard stays green. Each mutation below reproduces one approved
invariant's failure and asserts the guard reddens AND names the invariant id.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import hermes_yaml
import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "check_woodpecker_wiring.py"
sys.path.insert(0, str(SCRIPT.parent))

import check_woodpecker_wiring as cww

GATE = REPO / ".woodpecker" / "gate.yaml"
SUITE = REPO / ".woodpecker" / "nmm-suite.yaml"


def _copy_pair(tmp_path: Path) -> tuple[Path, Path]:
    """The two shipped files copied into a tmp .woodpecker tree; tests mutate these."""
    tree = tmp_path / ".woodpecker"
    tree.mkdir()
    gate, suite = tree / "gate.yaml", tree / "nmm-suite.yaml"
    shutil.copy2(GATE, gate)
    shutil.copy2(SUITE, suite)
    return gate, suite


def _edit(path: Path, mutate) -> None:
    """Load -> mutate in place -> write back, so tests mutate the real shape."""
    data = hermes_yaml.safe_load(path.read_bytes())
    mutate(data)
    path.write_text(hermes_yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _run(argv: list[str]):
    return cww.main(argv)


def _subprocess_run(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *argv], capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL, timeout=120, check=False)


# --- the green baseline and the file-level invariants ------------------------------------------


def test_shipped_files_pass_both_driving_modes(capsys):
    """The real repo files pass when imported AND when run as a subprocess (scripts/check
    runs the second shape; the twin test drives the first)."""
    assert cww.main([]) == 0, capsys.readouterr().out
    proc = _subprocess_run()
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_tree_without_woodpecker_dir_is_inert(tmp_path):
    """A tree that ships no .woodpecker/ at all (upstream clone, checker fixture repo) is
    inert, never a red invented out of absence — same rule as the divergence-drift leg."""
    tree = tmp_path / "repo"
    (tree / "scripts" / "ci").mkdir(parents=True)
    shutil.copy2(SCRIPT, tree / "scripts" / "ci" / "check_woodpecker_wiring.py")
    proc = subprocess.run([sys.executable, str(tree / "scripts" / "ci" /
                                                  "check_woodpecker_wiring.py")],
                          capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "violation" not in proc.stdout


def test_a_missing_named_file_fails_and_says_so(tmp_path, capsys):
    gate, suite = _copy_pair(tmp_path)
    assert cww.main([str(gate), str(suite)]) == 0, capsys.readouterr().out
    suite.unlink()
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert "nmm-suite.yaml" in out and "present" in out


def test_malformed_yaml_fails_with_its_own_line(tmp_path, capsys):
    gate, suite = _copy_pair(tmp_path)
    gate.write_text(gate.read_text(encoding="utf-8") + "\n steps: [oops\n", encoding="utf-8")
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert "gate.yaml" in out and "parse" in out


# --- step lists: exact membership and order (G2/G3/S2 + shape) ----------------------------------


def test_a_step_without_a_name_fails(tmp_path, capsys):
    gate, suite = _copy_pair(tmp_path)
    _edit(gate, lambda d: d["steps"][0].pop("name"))
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert "gate.yaml" in out and "shape" in out


def test_dropping_a_gate_step_names_the_expected_order(tmp_path, capsys):
    """The gate's four steps run in a fixed order (clone-config context first, rollback
    plan + divergence guard before check); deleting one must name the full contract."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate, lambda d: d["steps"].remove(d["steps"][2]))  # divergence-guard
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert "[G3]" in out and "divergence-guard" in out


def test_a_step_named_clone_fails(tmp_path, capsys):
    """`clone:` is a top-level SECTION; a step named clone is the build-1 shape where the
    built-in clone and a named clone step ran one after the other."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate, lambda d: d["steps"].insert(1, {"name": "clone",
                                                "image": "x", "commands": ["git clone y"]}))
    assert cww.main([str(gate), str(suite)]) == 1
    assert "[G2]" in capsys.readouterr().out


def test_reordered_gate_steps_fail(tmp_path, capsys):
    """Ordering is the contract: rollback-plan and divergence-guard must gate before check."""
    gate, suite = _copy_pair(tmp_path)

    def reorder(d):
        steps = d["steps"]
        steps.insert(0, steps.pop())  # check first

    _edit(gate, reorder)
    assert cww.main([str(gate), str(suite)]) == 1
    assert "[G3]" in capsys.readouterr().out


def test_suite_step_list_is_pinned_too(tmp_path, capsys):
    gate, suite = _copy_pair(tmp_path)
    _edit(suite, lambda d: d["steps"].pop())  # drop the suite step
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert "[S2]" in out and "run_tests" in out


# --- clone pins (G1/S1): both keys explicit, or plugin-git silently downsizes the clone ---------


@pytest.mark.parametrize("mutate, where", [
    (lambda d: d["clone"]["git"]["settings"].__setitem__("depth", 1), "gate"),
    (lambda d: d["clone"]["git"]["settings"].__setitem__("depth", 1), "suite"),
    (lambda d: d["clone"]["git"]["settings"].__setitem__("partial", True), "gate"),
    (lambda d: d["clone"]["git"]["settings"].pop("partial"), "gate"),
    (lambda d: d["clone"]["git"].pop("settings"), "suite"),
    (lambda d: d.pop("clone"), "gate"),
    (lambda d: d["clone"]["git"].__setitem__("image", "alpine/git:latest"), "suite"),
])
def test_clone_pin_drift_fails_in_either_file(tmp_path, capsys, mutate, where):
    """plugin-git 2.11.0 overrides each key alone (partial=true forces depth 1; honoring a
    depth still filters trees), so BOTH must stay explicit — build 1 died on exactly this.
    A non-plugin-git clone image is not the pinned contract either."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate if where == "gate" else suite, mutate)
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert "[G1]" in out
    assert ("nmm-suite.yaml" if where == "suite" else "gate.yaml") in out


# --- GH_TOKEN from_secret (G6): the 403 coin-flip body count ------------------------------------


def _step(d: dict, name: str) -> dict:
    return next(s for s in d["steps"] if s.get("name") == name)


@pytest.mark.parametrize("mutate", [
    lambda d: _step(d, "check")["environment"].__setitem__("GH_TOKEN", "ghp_replaceme123"),
    lambda d: _step(d, "rollback-plan")["environment"].pop("GH_TOKEN"),
    lambda d: _step(d, "divergence-guard")["environment"]["GH_TOKEN"].__setitem__(
        "from_secret", "OTHER_TOKEN"),
])
def test_gh_token_must_be_from_secret_on_the_three_github_steps(tmp_path, capsys, mutate):
    """Woodpecker hands secrets to commands steps ONLY through from_secret; when the
    injection went missing the steps called GitHub unauthenticated and the gate was a
    coin flip on the shared box IP's 60/h window — pipelines 273/276/277/280/284/307 died."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate, mutate)
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert "[G6]" in out and "GH_TOKEN" in out


def test_literal_token_string_fails_not_only_absence(tmp_path, capsys):
    """A literal token string in the YAML is both a wiring drift and a secret leak; a
    from_secret dict pointing at a different secret is a wiring drift too."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate, lambda d: _step(d, "check")["environment"].__setitem__(
        "GH_TOKEN", {"from_secret": "GITHUB_TOKEN"}))
    assert cww.main([str(gate), str(suite)]) == 1
    assert "[G6]" in capsys.readouterr().out


# --- step commands (G4/G5/S6): the right script, run in the right mode --------------------------


@pytest.mark.parametrize("step, mutate, iid", [
    ("rollback-plan", lambda d: _step(d, "rollback-plan").__setitem__(
        "commands", ["python scripts/something_else.py"]), "G4"),
    ("rollback-plan", lambda d: _step(d, "rollback-plan").pop("commands"), "G4"),
])
def test_rollback_plan_step_must_run_the_rollback_checker(tmp_path, capsys, step, mutate, iid):
    """Evan's ruling 2026-12-04: every PR carries a concrete ## Rollback; a prompt-only rule
    is skipped ~1/3 of the time by cheaper models, so the rule is mechanical at this step."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate, mutate)
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert f"[{iid}]" in out and "check_pr_rollback.py" in out


@pytest.mark.parametrize("mutate", [
    lambda d: _step(d, "divergence-guard").__setitem__(
        "commands", ["python scripts/check_upstream_divergence.py"]),
    lambda d: _step(d, "divergence-guard").__setitem__(
        "commands", ["python scripts/check_upstream_divergence.py --drift"]),
    lambda d: _step(d, "divergence-guard").__setitem__(
        "commands", ["python scripts/some_guard.py --ci"]),
])
def test_divergence_guard_step_must_run_the_ledger_guard_in_ci_mode(tmp_path, capsys, mutate):
    """The ledger protecting 39 house entries is enforced by THIS step; without --ci it is
    not the PR blast-radius gate, and dropping the script kills the guard silently."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate, mutate)
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert "[G5]" in out and "check_upstream_divergence.py" in out


def test_suite_step_must_enter_through_run_tests(tmp_path, capsys):
    """scripts/run_tests.sh is the only supported test entry (tests/AGENTS.md): it enforces
    CI parity — clean env, TZ=UTC, one subprocess per test file. Bare pytest is a
    different, more flattering test run."""
    gate, suite = _copy_pair(tmp_path)
    _edit(suite, lambda d: _step(d, "suite").__setitem__(
        "commands", ["HERMES_PYTHON=$PWD/.venv/bin/python pytest tests/"]))
    assert cww.main([str(gate), str(suite)]) == 1
    out = capsys.readouterr().out
    assert "[S6]" in out and "run_tests.sh" in out


# --- when: / labels: — who may start a build, where, and on which agents -------------------------


@pytest.mark.parametrize("where, mutate, iid", [
    ("gate", lambda d: d["when"]["event"].remove("manual"), "[G7]"),
    ("gate", lambda d: d["when"].pop("event"), "[G7]"),
    ("suite", lambda d: d["when"]["event"].remove("manual"), "[S3]"),
])
def test_manual_must_stay_in_when_event(tmp_path, capsys, where, mutate, iid):
    """This server has no webhook (ADR-222): an in-box poller asks GitHub whether heads
    moved and dispatches BUILD AS manual EVENTS. Drop `manual` and the pipeline simply
    never runs — green forever while gating nothing."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate if where == "gate" else suite, mutate)
    assert cww.main([str(gate), str(suite)]) == 1
    assert iid in capsys.readouterr().out


@pytest.mark.parametrize("where, mutate, iid", [
    ("gate", lambda d: d["when"].pop("branch"), "[G8]"),
    ("gate", lambda d: d["when"]["branch"]["exclude"].remove("nmm"), "[G8]"),
    ("suite", lambda d: d["when"].__setitem__("branch", "main"), "[S4]"),
    ("suite", lambda d: d["when"].__setitem__("branch", {"include": ["nmm"]}), "[S4]"),
])
def test_branch_gating_is_pinned_in_both_files(tmp_path, capsys, where, mutate, iid):
    """The shapes are deliberately different: gate's when.branch is a dict excluding nmm
    (two verdicts on one merge commit is two ways to be ambiguous — nmm-suite covers it),
    suite's is the scalar 'nmm' — the slow suite belongs to the merge branch only."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate if where == "gate" else suite, mutate)
    assert cww.main([str(gate), str(suite)]) == 1
    assert iid in capsys.readouterr().out


@pytest.mark.parametrize("where, mutate, iid", [
    ("gate", lambda d: d["labels"].__setitem__("role", "slow"), "[G9]"),
    ("gate", lambda d: d.pop("labels"), "[G9]"),
    ("suite", lambda d: d["labels"].__setitem__("role", "fast"), "[S5]"),
])
def test_agent_role_labels_are_pinned(tmp_path, capsys, where, mutate, iid):
    """The server runs one fast agent per labelled pool: a gate stuck behind the 40-minute
    suite (or a suite squatting the fast slot every PR in the fleet queues behind) is the
    failure this pin stops — placement was verified through /api/agents on 2026-12-05."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate if where == "gate" else suite, mutate)
    assert cww.main([str(gate), str(suite)]) == 1
    assert iid in capsys.readouterr().out


# --- the CLI contract: exit codes and the subprocess driving mode --------------------------------


def test_one_path_argument_is_a_usage_error(tmp_path, capsys):
    gate, _ = _copy_pair(tmp_path)
    assert cww.main([str(gate)]) == 2
    assert "usage" in capsys.readouterr().err.lower()


def test_a_mutated_pair_reddens_the_subprocess_too(tmp_path):
    """scripts/check runs the guard as a subprocess; pin that shape end to end, not just
    the imported main(): a stripped GH_TOKEN must give rc 1 and name [G6]."""
    gate, suite = _copy_pair(tmp_path)
    _edit(gate, lambda d: _step(d, "check")["environment"].pop("GH_TOKEN"))
    proc = _subprocess_run(str(gate), str(suite))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "[G6]" in proc.stdout


def test_scripts_check_runs_the_guard_as_a_leg():
    """The decision (t_dc7f28e3) is a scripts/check _GUARDS registration, not a bare
    pytest file: scripts/check runs no pytest, and the PR fast lane runs only
    scripts/check — an unregistered guard fires nowhere before merge. This pins the
    registration so the guard can never be quietly orphaned again."""
    check = str(REPO / "scripts" / "check")
    typo = subprocess.run([sys.executable, check, "--only", "woodpecker-wiring-x"],
                          cwd=REPO, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL, timeout=120,
                          check=False)
    assert typo.returncode == 2 and "woodpecker-wiring" in typo.stderr  # listed as valid
    green = subprocess.run([sys.executable, check, "--only", "woodpecker-wiring"],
                           cwd=REPO, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", stdin=subprocess.DEVNULL, timeout=600,
                           check=False)
    assert green.returncode == 0, green.stdout + green.stderr
    assert "1 checks, ok" in green.stdout
