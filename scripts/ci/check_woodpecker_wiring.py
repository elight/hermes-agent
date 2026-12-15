#!/usr/bin/env python3
"""Fail when the Woodpecker wiring drifts from the contract the house paid to learn.

Card t_14b4e73d (decision t_dc7f28e3, 2026-12-15). The repo's entire CI contract lives in
``.woodpecker/gate.yaml`` and ``.woodpecker/nmm-suite.yaml``, and nothing else reads them:
the divergence ledger guards marker TEXT, so a merge that deletes a step while leaving its
``# house:`` comment behind stays green. The body count says this fails silently:
``GH_TOKEN from_secret`` once went missing and pipelines 273/276/277/280/284/307 died on
GitHub's 403 coin flip; shallow-clone defaults killed build 1 (treeless clones have no
merge-base to diff); a dropped ``rollback-plan`` step reverts a ruling a prompt alone
skips about a third of the time. Every check here is a pure read of two tracked files:
no server, no API, no network.

A tree that ships no ``.woodpecker/`` directory at all (an upstream clone, a checker
fixture repo) is inert, never a red invented out of absence — same rule the
divergence-drift leg applies to a missing ledger. Inside a tree that does ship it, both
files must be present and parseable, and the invariants pinned here must hold.

    python scripts/ci/check_woodpecker_wiring.py                     # the shipped files
    python scripts/ci/check_woodpecker_wiring.py <gate> <suite>      # explicit paths

Exit codes: 0 = clean (or inert), 1 = violations, 2 = usage errors.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ruamel.yaml.error import YAMLError  # declared dep (pyproject pins ruamel.yaml)

from hermes_yaml import safe_load

DEFAULT_REL = (".woodpecker/gate.yaml", ".woodpecker/nmm-suite.yaml")
# Exact membership AND order (G3/S2). The gate order is the contract: deps builds the venv,
# rollback-plan and divergence-guard gate the PR before check judges it; the suite step is
# what runs scripts/run_tests.sh, the only supported test entry point.
GATE_STEPS = ("deps", "rollback-plan", "divergence-guard", "check")
SUITE_STEPS = ("deps", "check", "suite")
# The pins below are plugin-git 2.11.0's documented behavior (its defaults.go): partial
# defaults true (forces --filter=tree:0 and overrides depth), so BOTH settings must be
# explicit — each one alone is silently undone by the other default (build 1).
PLUGIN_GIT = "woodpeckerci/plugin-git"
# The gate steps that talk to GitHub. Woodpecker hands secrets to `commands` steps ONLY
# through `environment.<KEY>: {from_secret: <NAME>}`; a literal string is a leaked secret,
# and no injection at all means the step authenticates anonymously (see G6 message).
GITHUB_STEPS = ("rollback-plan", "divergence-guard", "check")
GH_TOKEN_PIN = {"from_secret": "GH_TOKEN"}
# Pinned command contracts (G4/G5/S6): step -> (invariant, script, required flag token,
# why the step exists). A renamed script or dropped flag turns a gate into decoration.
GATE_COMMANDS = {
    "rollback-plan": ("G4", "scripts/check_pr_rollback.py", None,
                      "it is what makes Evan's 2026-12-04 ruling mechanical: every PR body "
                      "carries a concrete ## Rollback (a prompt-only rule is skipped ~1/3 "
                      "of the time by cheaper models)"),
    "divergence-guard": ("G5", "scripts/check_upstream_divergence.py", "--ci",
                         "it is the only PR blast-radius gate for the divergence ledger; "
                         "without the explicit --ci the step's mode is whatever the "
                         "script's default becomes, not the PR gate"),
}
SUITE_COMMANDS = {
    "suite": ("S6", "scripts/run_tests.sh", None,
              "it is the only supported test entry (tests/AGENTS.md: CI parity — clean env, "
              "TZ=UTC, one subprocess per test file); bare pytest is a flattering lie"),
}


def _label(path: Path) -> str:
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)



def _load(path: Path, fails: list[str]) -> object | None:
    """One [present] and one [parse] line per file; returns the document or None."""
    if not path.is_file():
        fails.append(f"{_label(path)}: [present] the file is missing — the CI contract it "
                     "pins (steps, clone depth, secret wiring) would silently stop running.")
        return None
    try:
        data = safe_load(path.read_bytes())
    except (OSError, YAMLError) as exc:
        fails.append(f"{_label(path)}: [parse] the YAML does not load ({exc}) — the "
                     "pipeline itself would not run either.")
        return None
    if data is None:
        fails.append(f"{_label(path)}: [parse] the file is an empty document — a pipeline "
                     "with no steps gates nothing.")
        return None
    return data


def _steps(data: dict) -> list:
    steps = data.get("steps")
    return steps if isinstance(steps, list) else []


def _names_of_steps(steps: list, label: str, fails: list[str]) -> list:
    """One [shape] line per nameless step; returns the name list (None for a nameless one)."""
    names = []
    for pos, step in enumerate(steps):
        if not isinstance(step, dict) or not isinstance(step.get("name"), str):
            fails.append(f"{label}: [shape] step #{pos} has no name — a nameless step "
                         "cannot be pinned by this guard nor told apart in build logs.")
            names.append(None)
        else:
            names.append(step["name"])
    return names


def _check_step_list(label: str, names: list, expected: tuple, ids: tuple,
                     why: str, fails: list[str]) -> None:
    if "clone" in names:
        fails.append(f"{label}: [{ids[0]}] a step named 'clone' exists — clone: is a top-level "
                     "SECTION; a named clone step beside the built-in clone is the build-1 "
                     "shape (two clones, and the treeless one left no merge-base to gate).")
    if tuple(names) != expected:
        fails.append(f"{label}: [{ids[1]}] steps are {names}, expected {list(expected)} — "
                     f"{why} The exact list is the contract; the drift guard only reads "
                     "marker text, so a deleted step with its comment kept stays green.")


def _check_clone(label: str, data: dict, fails: list[str]) -> None:
    """G1 (and S1's "same clone pins"): only a top-level clone: section replaces the
    built-in clone, and the built-in one is depth-1 treeless — no merge-base to gate."""
    git = data.get("clone")
    git = git.get("git") if isinstance(git, dict) else None
    if not isinstance(git, dict):
        fails.append(f"{label}: [G1] the clone: section is missing or malformed — only a "
                     "top-level clone: section replaces the built-in clone, and the "
                     "built-in one is depth-1 treeless (this is what killed build 1).")
        return
    image = git.get("image")
    if not isinstance(image, str) or not image.startswith(PLUGIN_GIT):
        fails.append(f"{label}: [G1] clone.git.image is {image!r}, expected {PLUGIN_GIT!r}+ "
                     "— depth/partial are pinned against plugin-git 2.11.0; another image "
                     "changes the clone semantics the guard's other pins assume.")
    raw_settings = git.get("settings")
    settings = raw_settings if isinstance(raw_settings, dict) else {}
    depth = settings.get("depth")
    if depth is None or isinstance(depth, bool) or depth != 0:
        fails.append(f"{label}: [G1] clone.git.settings.depth is {depth!r}, expected 0 "
                     "explicit — a missing depth is overridden back to 1 by partial clone "
                     "(plugin-git 2.11.0), and a shallow tree has no merge-base to diff.")
    if "partial" not in settings or settings["partial"] is not False:
        fails.append(f"{label}: [G1] clone.git.settings.partial is "
                     f"{settings.get('partial', '<absent>')!r}, expected false explicit — "
                     "partial defaults true (--filter=tree:0), and a treeless clone cannot "
                     "answer git merge-base, so every diff-based check judges nothing.")


def _check_gh_token(label: str, by_name: dict, fails: list[str]) -> None:
    """G6: the GitHub-facing steps must carry GH_TOKEN via from_secret — no more, no less."""
    for name in GITHUB_STEPS:
        step = by_name.get(name)
        if not isinstance(step, dict):
            continue  # a missing/faked step is already reported by [G3]
        env = step.get("environment")
        token = env.get("GH_TOKEN") if isinstance(env, dict) else None
        if token != GH_TOKEN_PIN:
            fails.append(f"{label}: [G6] step '{name}' environment.GH_TOKEN is {token!r}, "
                         "expected {'from_secret': 'GH_TOKEN'} — Woodpecker injects secrets "
                         "into commands steps ONLY via from_secret; without it the step "
                         "calls GitHub unauthenticated and the gate is a 60-req/h coin flip "
                         "(pipelines 273/276/277/280/284/307 died exactly this way).")


def _check_commands(label: str, by_name: dict, contract: dict, fails: list[str]) -> None:
    """G4/G5/S6: the pinned script, run with the pinned flag, or the step gates nothing."""
    for name, (iid, script, flag, why) in contract.items():
        step = by_name.get(name)
        if not isinstance(step, dict):
            continue  # a missing step is already reported by [G3]/[S2]
        raw = step.get("commands")
        commands = [str(c) for c in raw] if isinstance(raw, list) else []
        text = " ".join(commands)
        tokens = {tok for cmd in commands for tok in cmd.split()}
        missing = [m for m in (script if script not in text else None,
                               flag if flag and flag not in tokens else None) if m]
        if missing:
            pinned = script + (f" {flag}" if flag else "")
            fails.append(f"{label}: [{iid}] step '{name}' commands lack "
                         f"{' and '.join(missing)} (pinned: {pinned}) — {why}.")


def _check_when_labels(label: str, data: dict, iids: tuple, branch_mode: str,
                       role: str, fails: list[str]) -> None:
    """G7/G8/G9 and S3/S4/S5: what may start a build, on which branch, on which agents."""
    event_iid, branch_iid, role_iid = iids
    when = data.get("when")
    when = when if isinstance(when, dict) else {}
    event = when.get("event")
    if not isinstance(event, list) or "manual" not in event:
        fails.append(f"{label}: [{event_iid}] when.event is {event!r} without 'manual' — "
                     "this server has no webhook (ADR-222): the poller dispatches every "
                     "build as a manual event, so without it the pipeline never runs.")
    branch = when.get("branch")
    if branch_mode == "exclude":
        exclude = branch.get("exclude") if isinstance(branch, dict) else None
        if not isinstance(exclude, list) or "nmm" not in exclude:
            fails.append(f"{label}: [{branch_iid}] when.branch is {branch!r} — it must be a "
                         "mapping whose exclude list names nmm; on nmm the fast gate would "
                         "re-run the whole upstream merge against main (a second, "
                         "ambiguous verdict; nmm-suite already owns that branch).")
    elif branch != "nmm":
        fails.append(f"{label}: [{branch_iid}] when.branch is {branch!r}, expected the "
                     "scalar 'nmm' — the slow suite belongs to the merge branch only; "
                     "everywhere else it would occupy the slow pool gating nothing.")
    labels = data.get("labels")
    actual = labels.get("role") if isinstance(labels, dict) else None
    if actual != role:
        fails.append(f"{label}: [{role_iid}] labels.role is {actual!r}, expected {role!r} "
                     "— the server has one agent per labelled pool; the gate must not "
                     "queue behind the 40-minute suite, and the suite must not squat the "
                     "fast slot every PR in the fleet waits on.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pin the Woodpecker wiring invariants (card t_14b4e73d).")
    parser.add_argument("paths", nargs="*",
                        help="optional: <gate.yaml> <nmm-suite.yaml> paths to judge instead "
                             "of the shipped ones (for tests/fixtures)")
    args = parser.parse_args(argv)
    if len(args.paths) == 1:
        print("usage: pass either no paths (the shipped files) or both paths", file=sys.stderr)
        return 2
    if args.paths:
        gate, suite = (Path(p) for p in args.paths)
    else:
        gate, suite = (REPO / rel for rel in DEFAULT_REL)
        if not (REPO / ".woodpecker").is_dir():
            return 0  # inert: this tree ships no Woodpecker wiring to judge

    fails: list[str] = []
    docs = []
    for path in (gate, suite):
        data = _load(path, fails)
        if data is not None and not isinstance(data, dict):
            fails.append(f"{_label(path)}: [shape] the top level is not a mapping — a "
                         "Woodpecker pipeline file is a mapping of when/labels/clone/steps.")
            data = None
        docs.append(data)

    for data, label, expected, ids, why, gate_only, contract, when_ids, when_kw in (
        (docs[0], _label(gate), GATE_STEPS, ("G2", "G3"),
         "deps builds the venv, rollback-plan and divergence-guard gate the PR before check;",
         True, GATE_COMMANDS, ("G7", "G8", "G9"), {"branch_mode": "exclude", "role": "fast"}),
        # ("G2", "S2") for the suite is deliberate: "no step named clone" is the same
        # invariant in both files (spec S1: "G2 applies"); only the step list is per-file.
        (docs[1], _label(suite), SUITE_STEPS, ("G2", "S2"),
         "the suite step is what runs scripts/run_tests.sh, the only supported test entry;",
         False, SUITE_COMMANDS, ("S3", "S4", "S5"), {"branch_mode": "scalar", "role": "slow"}),
    ):
        if data is None:
            continue
        _check_clone(label, data, fails)
        steps = _steps(data)
        names = _names_of_steps(steps, label, fails)
        _check_step_list(label, names, expected, ids, why, fails)
        by_name = {n: s for s, n in zip(steps, names, strict=True) if isinstance(s, dict)}
        _check_commands(label, by_name, contract, fails)
        _check_when_labels(label, data, when_ids, fails=fails, **when_kw)
        if gate_only:
            # G6 is a gate-file invariant: the suite never talks to GitHub, and a GH_TOKEN
            # there is not pinned — its `check` step deliberately has no GitHub access.
            _check_gh_token(label, by_name, fails)

    if fails:
        print("\n".join(fails))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
