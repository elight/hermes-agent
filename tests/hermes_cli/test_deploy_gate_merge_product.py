"""The drifted-base merge-product proof on ``kanban.pr_hold.no_ci_repos`` repos.

Card t_35f5c36c, carrying out Evan's 2026-12-18 ruling on t_0b3e437c: on a no-CI
repo a drifted base is decided by PROOF, not by the bare "main moved" fact —
``git merge-tree`` must merge cleanly, no new main commit may touch a PR-owned
file (overlap still forces the re-fold), and the product must change exactly the
reviewed files, byte-for-byte the attested head. CI repos keep the ancestry leg
byte-identical; this file pins BOTH directions.

Three layers, matching the existing deploy-gate family's shape
(tests/hermes_cli/test_deploy_pipeline_gates.py): the pure decision function via
``evaluate()`` with stand-in probes; ``MainDriftProbe`` command SHAPES via the
scripted ``run`` seam; and end-to-end scenes against a REAL local git (offline —
"origin" is a local bare repo reached through ``url.<base>.insteadOf``).
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from hermes_cli import deploy_gate, pr_pipeline
from hermes_cli.deploy_gate import DriftVerdict, MergeProductVerdict
from hermes_cli.pr_pipeline import PipelineError

REPO = "elight/hermes-agent"
PROFILE = "principal-engineer"
SHA = "a" * 40   # reviewed head
TIP = "b" * 40   # fresh origin/main tip
MB = "c" * 40    # reviewed base (merge-base of TIP and SHA)
TREE = "d" * 40  # merge-product tree oid
GIT_BIN = shutil.which("git") or "git"  # the class skipif guards real use; the `or` types it

BODY_OK = """## Summary
Teaches the drift leg to prove the merge product on no-CI repos.

## Rollback
- `git revert <merge-sha>` on main and push
- ops redeploys main and re-runs the gate

## Test plan
scripts/run_tests.sh tests/hermes_cli/test_deploy_gate_merge_product.py
"""


@dataclass
class Comment:
    author: str
    body: str
    id: int = 1


def _comments(*verdicts: str) -> list[Comment]:
    return [Comment(PROFILE, f"[{PROFILE}] VERDICT: {v}") for v in verdicts]


def _pull(body: str = BODY_OK) -> dict:
    return {"state": "open", "body": body,
            "head": {"sha": SHA}, "base": {"ref": "main"}}


class FakeGitHub:
    """pr_pipeline.GitHub stand-in: open reviewed PR, attested at head, CI green."""

    def __init__(self, *, pr=None, att=None):
        self._pr = pr if pr is not None else _pull()
        self._att = att if att is not None else (True, ["attestation at head: attested"])

    def pull_request(self, repo, number):
        return self._pr

    def attestation_at_head(self, repo, number, head):
        return self._att

    def ci_state_at_head(self, repo, head):
        return "success", [], ["statuses: none", "check-runs: none"]


class MergeDrift:
    """``MainDriftProbe`` stand-in that RECORDS whether the proof was asked for.

    ``merge_product=False`` on the call means the caller did not ask for a proof;
    the stand-in then answers ``merge=None`` exactly like the real probe does.
    """

    def __init__(self, *, merge=None, ancestor=False, boom=None):
        self._merge = merge
        self._ancestor = ancestor
        self._boom = boom
        self.merge_asks: list[bool] = []

    def probe(self, *, repo, pr_number, base_ref, head, merge_product=False):
        self.merge_asks.append(merge_product)
        if self._boom:
            raise PipelineError("simulated: git fetch origin unreachable")
        if self._ancestor:
            return DriftVerdict(ancestor=True, main_tip=TIP, reviewed_base=TIP)
        return DriftVerdict(ancestor=False, main_tip=TIP, reviewed_base=MB,
                            merge=self._merge if merge_product else None)


_MERGE_PASS = MergeProductVerdict(
    clean=True, product_tree=TREE, conflict_detail="",
    pr_files=("src/a.py",), main_moved_files=("docs/b.md",),
    landed_files=("src/a.py",), mismatched_files=())


def _merge_ok(**over) -> MergeProductVerdict:
    """A PASSING proof; cells override exactly the fact under test."""
    return replace(_MERGE_PASS, **over)


def _evaluate(*, drift, no_ci: bool, gh=None, comments=None):
    return deploy_gate.evaluate(repo=REPO, pr_number=134, task_id="t_35f5c36c",
                                profile=PROFILE, gh=gh or FakeGitHub(),
                                comments=_comments("go") if comments is None else comments,
                                task_sources=deploy_gate.TaskVerdictSources(),
                                drift=drift, no_ci=no_ci)


# --- evaluate(): the decision table -------------------------------------------------------


class TestNoCiDriftProof:
    def test_unrelated_main_movement_proves_and_passes(self):
        drift = MergeDrift(merge=_merge_ok())
        report = _evaluate(drift=drift, no_ci=True)
        assert report.ok and not report.reasons, report.reasons
        assert drift.merge_asks == [True]  # a drifted no-CI merge MUST ask for proof
        assert any("no-CI merge-product proof" in line and "t_0b3e437c" in line
                   for line in report.evidence)
        # The bare drift fact still prints — operators grep for it either way.
        assert any(f"main drifted {MB}..{TIP} since review" in line
                   for line in report.evidence)

    def test_main_touching_a_pr_owned_file_refuses_with_refold(self):
        drift = MergeDrift(merge=_merge_ok(main_moved_files=("docs/b.md", "src/a.py")))
        report = _evaluate(drift=drift, no_ci=True)
        assert not report.ok and not report.undecided
        reason = " ".join(report.reasons)
        assert "new main commits touch PR-owned files (src/a.py)" in reason
        assert "fold current origin/main into the branch" in reason
        assert "t_0b3e437c" in reason

    def test_conflicting_merge_refuses(self):
        drift = MergeDrift(merge=_merge_ok(clean=False, conflict_detail="Auto-merging src/a.py"))
        report = _evaluate(drift=drift, no_ci=True)
        assert not report.ok
        reason = " ".join(report.reasons)
        assert "does not merge cleanly" in reason and "Auto-merging src/a.py" in reason
        assert "t_0b3e437c" in reason

    def test_landing_scope_mismatch_refuses(self):
        # The product would ship a file the reviewed PR does not own — the exact
        # "unreviewed bytes" class this gate exists to catch, now caught by proof.
        drift = MergeDrift(merge=_merge_ok(landed_files=("src/a.py", "src/sneaked.py")))
        report = _evaluate(drift=drift, no_ci=True)
        assert not report.ok
        reason = " ".join(report.reasons)
        assert "does not land exactly" in reason and "src/sneaked.py" in reason

    def test_landing_scope_missing_file_refuses(self):
        drift = MergeDrift(merge=_merge_ok(landed_files=()))
        report = _evaluate(drift=drift, no_ci=True)
        assert not report.ok
        assert "absent: src/a.py" in " ".join(report.reasons)

    def test_byte_mismatch_refuses(self):
        drift = MergeDrift(merge=_merge_ok(mismatched_files=("src/a.py",)))
        report = _evaluate(drift=drift, no_ci=True)
        assert not report.ok
        assert "does not carry the reviewed bytes for src/a.py" in " ".join(report.reasons)

    def test_probe_that_answers_nothing_is_undecided_not_pass(self):
        # Contract violation fail-closed: drifted no-CI base with no proof answer.
        drift = MergeDrift(merge=None)
        report = _evaluate(drift=drift, no_ci=True)
        assert report.undecided and not report.ok
        assert "cannot prove the merge product" in " ".join(report.reasons)

    def test_no_ci_ancestor_keeps_the_legacy_line_and_never_ships_proof(self):
        drift = MergeDrift(ancestor=True)
        report = _evaluate(drift=drift, no_ci=True)
        assert report.ok, report.reasons
        assert any("is an ancestor of head" in line for line in report.evidence)

    def test_ci_repo_drift_refusal_byte_identical_and_proof_never_asked(self):
        # The ruling did NOT relax CI repos: legacy text, legacy exit, and the proof
        # is not even asked for (merge_product stays False on the probe call).
        drift = MergeDrift(merge=_merge_ok())  # stand-in WOULD answer — must not be asked
        report = _evaluate(drift=drift, no_ci=False)
        assert not report.ok and not report.undecided
        assert drift.merge_asks == [False]
        assert report.reasons == [
            f"origin/main moved {MB}..{TIP} past the reviewed base, so the merge product "
            f"is a base+head re-merge nobody reviewed (receipts: hermes-reconciler#27, "
            f"ops-scripts#23): fold current origin/main into the branch, get CI green at "
            f"the new head, and get a fresh review — pure ancestry, an overlap between "
            f"the ranges never rescues a stale base"
        ]

    def test_attestation_still_gates_before_any_drift_bonus(self):
        # Proof-passing drift must NOT outrun the attestation leg: unattested head on
        # a no-CI repo stays refused even when the merge product is perfect.
        gh = FakeGitHub(att=(False, ["no attestation found"]))
        report = _evaluate(drift=MergeDrift(merge=_merge_ok()), no_ci=True, gh=gh)
        assert not report.ok
        assert "no reviewer attestation" in " ".join(report.reasons)


# --- main(): exit codes and printed evidence -----------------------------------------------


def _main(drift, *, no_ci: bool, monkeypatch, capsys):
    monkeypatch.setattr(pr_pipeline, "is_no_ci_repo", lambda repo: no_ci)
    rc = deploy_gate.main(
        ["--repo", REPO, "--pr", "134", "--task", "t_35f5c36c"],
        gh=FakeGitHub(), comments_fn=lambda board, task: _comments("go"),
        task_fn=lambda board, task: deploy_gate.TaskVerdictSources(),
        drift_probe=drift)
    return rc, capsys.readouterr().out


class TestMainExitCodes:
    def test_proof_pass_exits_zero(self, monkeypatch, capsys):
        rc, out = _main(MergeDrift(merge=_merge_ok()), no_ci=True,
                        monkeypatch=monkeypatch, capsys=capsys)
        assert rc == deploy_gate.EXIT_GO
        assert "[gate] MERGE GO" in out and "no-CI merge-product proof" in out

    def test_overlap_refusal_exits_two_with_evidence(self, monkeypatch, capsys):
        drift = MergeDrift(merge=_merge_ok(main_moved_files=("src/a.py",)))
        rc, out = _main(drift, no_ci=True, monkeypatch=monkeypatch, capsys=capsys)
        assert rc == deploy_gate.EXIT_REFUSED
        assert "[gate] refuse:" in out and "PR-owned files (src/a.py)" in out

    def test_ci_repo_drift_still_exits_two(self, monkeypatch, capsys):
        rc, out = _main(MergeDrift(merge=_merge_ok()), no_ci=False,
                        monkeypatch=monkeypatch, capsys=capsys)
        assert rc == deploy_gate.EXIT_REFUSED
        assert "pure ancestry, an overlap between the ranges never rescues" in out


# --- MainDriftProbe: command shapes (scripted run seam) -------------------------------------


@dataclass
class Proc:
    """subprocess.CompletedProcess stand-in for scripted git runs."""

    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


ORIGIN_URL = "git@github.com:elight/hermes-agent.git\n"


def _scripted_probe(results, *, repo_dir="/repo"):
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


def _drifted_git(merge_results):
    """Ancestry legs for a DRIFTED merge, followed by ``merge_results`` (proof legs).
    Sequence: origin url, fetch, rev-parse x2, is-ancestor (rc 1), merge-base."""
    return [Proc(0, ORIGIN_URL), Proc(0), Proc(0, TIP + "\n"), Proc(0, SHA + "\n"),
            Proc(1), Proc(0, MB + "\n"), *merge_results]


def _subcommand(argv):
    """The git subcommand of a probe argv, skipping ``-C <dir>`` and ``-c k=v`` globals."""
    it = iter(argv[1:])
    for tok in it:
        if tok in ("-C", "-c"):
            next(it)
        else:
            return tok
    raise AssertionError(f"no subcommand in {argv}")


class TestMergeProductProbeScripted:
    def _proof_legs(self, *, clean=True, paths="src/a.py\0"):
        return [Proc(0 if clean else 1, TREE + "\n"
                     + ("" if clean else "Auto-merging src/a.py\nCONFLICT (content)\n")),
                Proc(0, paths),                        # pr diff (reviewed_base..head)
                Proc(0, "docs/b.md\0"),                # main-moved diff
                Proc(0, paths),                        # landed diff (main_tip..tree)
                Proc(0, "100644 blob 1111\tsrc/a.py\n"),   # head blobs
                Proc(0, "100644 blob 1111\tsrc/a.py\n")]   # product blobs

    def test_proof_runs_after_the_ancestry_leg_in_pinned_order(self):
        probe, calls = _scripted_probe(_drifted_git(self._proof_legs()))
        verdict = probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA,
                              merge_product=True)
        assert not verdict.ancestor and verdict.merge is not None
        assert verdict.merge.clean and verdict.merge.product_tree == TREE
        assert [_subcommand(c[0]) for c in calls] == ["config", "fetch", "rev-parse",
                                                      "rev-parse", "merge-base",
                                                      "merge-base", "merge-tree",
                                                      "diff", "diff", "diff",
                                                      "ls-tree", "ls-tree"]
        merge_tree = calls[6][0]
        assert merge_tree[:6] == ["git", "-C", "/repo", "merge-tree", "--write-tree", TIP]
        # The diffs are path-exact (-z) and rename-blind (--no-renames), so a main-side
        # rename cannot hide the old path from the overlap check.
        assert calls[7][0][3:7] == ["diff", "--name-only", "-z", "--no-renames"]

    def test_ancestor_skips_the_proof_legs_entirely(self):
        results = [Proc(0, ORIGIN_URL), Proc(0), Proc(0, TIP + "\n"), Proc(0, SHA + "\n"),
                   Proc(0), Proc(0, TIP + "\n")]
        probe, calls = _scripted_probe(results)
        verdict = probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA,
                              merge_product=True)
        assert verdict.ancestor and verdict.merge is None
        assert len(calls) == 6  # no merge-tree, no diffs: the ancestry pass is unchanged

    def test_merge_tree_hard_error_is_pipeline_error(self):
        results = _drifted_git([Proc(129, "", "error: unknown option `write-tree'")])
        probe, calls = _scripted_probe(results)
        with pytest.raises(PipelineError, match="merge-tree"):
            probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA,
                        merge_product=True)
        assert len(calls) == 7  # fails at merge-tree: nothing after it ran

    def test_unparsable_product_tree_is_pipeline_error(self):
        results = _drifted_git([Proc(0, "not-a-tree-oid\n")])
        probe, _ = _scripted_probe(results)
        with pytest.raises(PipelineError, match="product tree"):
            probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA,
                        merge_product=True)

    def test_conflict_detail_reaches_the_verdict(self):
        results = _drifted_git(self._proof_legs(clean=False))
        probe, _ = _scripted_probe(results)
        verdict = probe.probe(repo=REPO, pr_number=134, base_ref="main", head=SHA,
                              merge_product=True)
        merge = verdict.merge
        assert merge is not None and not merge.clean
        assert "CONFLICT" in merge.conflict_detail


# --- End-to-end against a real local git -----------------------------------------------------


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
class TestMergeProductRealGit:
    """Offline scenes: local bare 'origin' behind a url.insteadOf rewrite, PR head
    at refs/pull/134/head — the exact ref layout GitHub serves. Every scene proves
    the proof against git's REAL three-way merge, not a scripted transcript."""

    def _git(self, cwd, *args):
        proc = subprocess.run(
            [GIT_BIN, "-C", str(cwd), *args], capture_output=True,
            text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
            check=False)
        assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr.strip()}"
        return proc.stdout.strip()

    def _commit(self, cwd, message, edits):
        for name, text in edits.items():
            path = Path(cwd) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if text is None:
                path.unlink()
            else:
                path.write_text(text, encoding="utf-8")
        ident = ("-c", "user.name=gate-test", "-c", "user.email=gate@test.invalid",
                 "-c", "commit.gpgsign=false")
        self._git(cwd, *ident, "add", "-A", ".")
        self._git(cwd, *ident, "commit", "-m", message)
        return self._git(cwd, "rev-parse", "HEAD")

    def _clone(self, url, dest):
        subprocess.run([GIT_BIN, "clone", str(url), str(dest)],
                       capture_output=True, text=True, encoding="utf-8",
                       stdin=subprocess.DEVNULL, check=True)

    FEATURE_BASE = "line1\nline2\nline3\nline4\nline5\nline6\n"
    FEATURE_PR = "PR line1\nline2\nline3\nline4\nline5\nline6\n"
    # Far-apart edits merge cleanly; the same line does not (verified against real
    # git: adjacent changed lines conflict in diff3 — the clean scene leaves a gap).
    FEATURE_MAIN_CLEAN = "line1\nline2\nline3\nline4\nline5\nMAIN line6\n"
    FEATURE_MAIN_CONFLICT = "MAIN line1\nline2\nline3\nline4\nline5\nline6\n"

    def _scene(self, tmp_path, *, main_edits, pr_deletes_feature=False):
        """main moves while PR 134 (refs/pull/134/head) edits feature.txt line 1.
        ``main_edits`` are applied to seed on main after the branch point."""
        origin = tmp_path / "origin.git"
        subprocess.run([GIT_BIN, "init", "--bare", "--initial-branch=main", str(origin)],
                       capture_output=True, text=True, encoding="utf-8",
                       stdin=subprocess.DEVNULL, check=True)
        seed = tmp_path / "seed"
        self._clone(origin, seed)
        self._commit(seed, "base", {"feature.txt": self.FEATURE_BASE,
                                    "docs/b.md": "docs\n"})
        self._git(seed, "push", "origin", "main")
        work = tmp_path / "work"
        self._clone(origin, work)
        self._git(work, "checkout", "-b", "feature")
        if pr_deletes_feature:
            (work / "feature.txt").unlink()
            head = self._commit(work, "pr-delete", {})
        else:
            head = self._commit(work, "pr", {"feature.txt": self.FEATURE_PR})
        self._git(work, "push", "origin", "HEAD:refs/pull/134/head")
        if main_edits:
            self._commit(seed, "main moved", main_edits)
            self._git(seed, "push", "origin", "main")
        self._git(work, "config", f"url.{origin}.insteadOf", ORIGIN_URL.strip())
        self._git(work, "remote", "set-url", "origin", ORIGIN_URL.strip())
        return work, head

    def _probe(self, work, head):
        probe = deploy_gate.MainDriftProbe(repo_dir=str(work))
        return probe.probe(repo=REPO, pr_number=134, base_ref="main", head=head,
                           merge_product=True)

    def test_unrelated_main_move_proves_a_clean_file_exact_product(self, tmp_path):
        work, head = self._scene(tmp_path, main_edits={"later.txt": "C\n"})
        verdict = self._probe(work, head)
        assert not verdict.ancestor
        merge = verdict.merge
        assert merge is not None and merge.clean
        assert merge.pr_files == ("feature.txt",)
        assert merge.main_moved_files == ("later.txt",)
        assert merge.landed_files == ("feature.txt",)
        assert merge.mismatched_files == ()  # byte-for-byte the reviewed head
        evidence, reasons = deploy_gate._no_ci_merge_product_verdict(
            merge, base_ref="main", head=head, main_tip=verdict.main_tip,
            reviewed_base=verdict.reviewed_base)
        assert reasons == [] and len(evidence) == 1

    def test_main_editing_the_same_file_elsewhere_forces_refold(self, tmp_path):
        # A CLEAN three-way merge (different lines) must still refuse: main touched a
        # PR-owned file, so the combined content is bytes the reviewer never saw.
        work, head = self._scene(tmp_path, main_edits={"feature.txt": self.FEATURE_MAIN_CLEAN})
        verdict = self._probe(work, head)
        merge = verdict.merge
        assert merge is not None and merge.clean  # git itself merges it fine...
        assert "feature.txt" in merge.pr_files and "feature.txt" in merge.main_moved_files
        _, reasons = deploy_gate._no_ci_merge_product_verdict(
            merge, base_ref="main", head=head, main_tip=verdict.main_tip,
            reviewed_base=verdict.reviewed_base)
        assert any("touch PR-owned files (feature.txt)" in r for r in reasons)
        assert any("fold current origin/main" in r for r in reasons)

    def test_conflicting_scene_refuses_on_the_conflict_leg(self, tmp_path):
        work, head = self._scene(tmp_path, main_edits={"feature.txt": self.FEATURE_MAIN_CONFLICT})
        verdict = self._probe(work, head)
        merge = verdict.merge
        assert merge is not None and not merge.clean
        assert "CONFLICT" in merge.conflict_detail
        _, reasons = deploy_gate._no_ci_merge_product_verdict(
            merge, base_ref="main", head=head, main_tip=verdict.main_tip,
            reviewed_base=verdict.reviewed_base)
        assert any("does not merge cleanly" in r for r in reasons)

    def test_deleted_pr_file_lands_as_deleted_and_bytes_match(self, tmp_path):
        # The PR deletes feature.txt; main moves elsewhere. The product must show the
        # deletion, and "absent on both sides" must NOT read as a byte mismatch.
        work, head = self._scene(tmp_path, main_edits={"later.txt": "C\n"},
                                 pr_deletes_feature=True)
        verdict = self._probe(work, head)
        merge = verdict.merge
        assert merge is not None and merge.clean
        assert merge.pr_files == ("feature.txt",)
        assert merge.landed_files == ("feature.txt",)
        assert merge.mismatched_files == ()
        evidence, reasons = deploy_gate._no_ci_merge_product_verdict(
            merge, base_ref="main", head=head, main_tip=verdict.main_tip,
            reviewed_base=verdict.reviewed_base)
        assert reasons == [] and "1 reviewed file(s)" in evidence[0]

    def test_main_rename_of_a_pr_file_refuses_via_no_renames_diff(self, tmp_path):
        # git merge-tree would auto-resolve the rename, but --no-renames keeps the OLD
        # path in main_moved_files, so the overlap check still refuses.
        work, head = self._scene(tmp_path, main_edits={})
        # apply the rename on top of seed (scene helper committed the base already)
        seed = tmp_path / "seed"
        self._git(seed, "mv", "feature.txt", "renamed.txt")
        ident = ("-c", "user.name=gate-test", "-c", "user.email=gate@test.invalid",
                 "-c", "commit.gpgsign=false")
        self._git(seed, *ident, "commit", "-m", "rename on main")
        self._git(seed, "push", "origin", "main")
        verdict = self._probe(work, head)
        merge = verdict.merge
        assert merge is not None
        assert "feature.txt" in merge.main_moved_files
        _, reasons = deploy_gate._no_ci_merge_product_verdict(
            merge, base_ref="main", head=head, main_tip=verdict.main_tip,
            reviewed_base=verdict.reviewed_base)
        assert reasons and any("touch PR-owned files" in r for r in reasons)
