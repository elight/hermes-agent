"""``hermes_bootstrap_python`` must find the tool store through a profile-scoped HERMES_HOME.

A Hermes worker's shell (and anything it spawns, including the lefthook pre-commit
hooks) exports ``HERMES_HOME=<root>/profiles/<name>``. That profile home has no
``tools`` store — the downloaded interpreters live beside the ROOT home — so a
lookup that stops at ``$HERMES_HOME/tools`` finds no bootstrap Python and every
hook leg dies on the hook itself, payload-independent ("no bootstrap Python
found"; reproduced on every commit from a dispatched worker on 2026-12-04).
The account-store fallback candidate keeps the hook chain self-sufficient in
exactly the way ``env -u HERMES_HOME`` used to paper over by hand.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.platforms("posix")

REPO = Path(__file__).resolve().parents[2]
ACTIVATION = REPO / "scripts" / "_activation.sh"


def _make_store_interpreter(store: Path, name: str) -> Path:
    python = store / f"python-{name}" / "bin" / "python3"
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    return python


def _ask(
    tmp_path: Path,
    *,
    hermes_home: Path | str | None,
    runtime_dir: Path | None,
    function: str = "hermes_bootstrap_python",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Source scripts/_activation.sh and print the function's answer for a
    checkout that has no ``.venv``/``venv`` of its own."""
    repo = tmp_path / "checkout"
    repo.mkdir(exist_ok=True)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "LANG": "C.UTF-8"}
    if hermes_home is not None:
        env["HERMES_HOME"] = str(hermes_home)
    if runtime_dir is not None:
        env["HERMES_RUNTIME_DIR"] = str(runtime_dir)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", "-c", f'set -u; . "$1"; {function} "$2" sh', "activation",
         str(ACTIVATION), str(repo)],
        env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL, check=False,
    )


def _store_globs(store: Path) -> list[str]:
    """The candidate patterns ``hermes_bootstrap_python`` probes inside one store,
    mirroring the glob order in scripts/_activation.sh."""
    return [
        f"{store}/python-*/bin/python3",
        f"{store}/python-*/python.exe",
        f"{store}/python-*/bin/python",
        f"{store}/python-*/bin/python.exe",
    ]


def test_profile_scoped_hermes_home_falls_back_to_the_account_tools_store(tmp_path: Path) -> None:
    """HERMES_HOME=<root>/profiles/<name> has no tools dir; the store sits at the root.

    The lookup must fall through to $HOME/.hermes/tools (the resolution
    ``env -u HERMES_HOME`` gives) instead of returning 1: this is the exact
    environment a dispatched kanban worker's pre-commit hooks run in.
    """
    profile_home = tmp_path / "home" / ".hermes" / "profiles" / "worker"
    profile_home.mkdir(parents=True)
    account_python = _make_store_interpreter(tmp_path / "home" / ".hermes" / "tools", "3.12.11")

    run = _ask(tmp_path, hermes_home=profile_home, runtime_dir=None)

    assert run.returncode == 0, run.stderr
    assert Path(run.stdout.strip()) == account_python


def test_explicit_runtime_dir_still_outranks_the_account_store(tmp_path: Path) -> None:
    """The fallback is LAST: HERMES_RUNTIME_DIR and an intact HERMES_HOME store win."""
    hermes_home = tmp_path / "home" / ".hermes"
    _make_store_interpreter(hermes_home / "tools", "account")
    runtime_python = _make_store_interpreter(tmp_path / "runtime", "runtime")

    run = _ask(tmp_path, hermes_home=hermes_home, runtime_dir=tmp_path / "runtime")

    assert run.returncode == 0, run.stderr
    assert Path(run.stdout.strip()) == runtime_python


def test_hermes_home_store_outranks_the_account_fallback(tmp_path: Path) -> None:
    """When $HERMES_HOME/tools exists it wins over the account fallback, unchanged."""
    hermes_home = tmp_path / "env-home"  # deliberately NOT under $HOME/.hermes
    hermes_python = _make_store_interpreter(hermes_home / "tools", "hermes")
    account_python = _make_store_interpreter(tmp_path / "home" / ".hermes" / "tools", "account")

    run = _ask(tmp_path, hermes_home=hermes_home, runtime_dir=None)

    assert run.returncode == 0, run.stderr
    assert Path(run.stdout.strip()) == hermes_python
    assert Path(run.stdout.strip()) != account_python


def test_no_store_anywhere_still_refuses(tmp_path: Path) -> None:
    """The refusal path is preserved: no .venv, no store, no candidate, return 1.

    Tool-store protection tests fake HOME into an empty dir, so the account
    fallback must stay inert (not reach for the real $HOME) under a faked HOME.
    """
    run = _ask(tmp_path, hermes_home=None, runtime_dir=None)

    assert run.returncode == 1
    assert run.stdout.strip() == ""


def test_every_rung_missing_reports_every_searched_path_in_order(tmp_path: Path) -> None:
    """A total miss names every path it probed, in probe order, on stderr.

    "run setup-hermes.sh" alone sent two workers digging for an hour (PR #34
    commit message); the report must show which stores were actually searched.
    """
    runtime_store = tmp_path / "runtime-store"
    runtime_store.mkdir()
    hermes_home = tmp_path / "home" / ".hermes" / "profiles" / "worker"
    hermes_home.mkdir(parents=True)
    repo = tmp_path / "checkout"

    run = _ask(tmp_path, hermes_home=hermes_home, runtime_dir=runtime_store)

    assert run.returncode == 1
    lines = run.stderr.splitlines()
    assert lines[0] == "no bootstrap Python found; run setup-hermes.sh"
    assert lines[1] == "searched, in order:"
    expected = [
        f"{repo}/.venv/bin/python",
        f"{repo}/.venv/Scripts/python.exe",
        f"{repo}/venv/bin/python",
        f"{repo}/venv/Scripts/python.exe",
        *_store_globs(runtime_store),
        # The ../tools rung is reported with its `..` intact, never normalized.
        *_store_globs(Path(f"{repo}/../tools")),
        *_store_globs(hermes_home / "tools"),
        *_store_globs(tmp_path / "home" / ".hermes" / "tools"),
    ]
    assert lines[2:] == [f"  {path}" for path in expected]


@pytest.mark.parametrize("home_form", ["unset", "default", "default-slash"])
def test_the_account_store_is_searched_once_when_hermes_home_is_the_default_home(
    tmp_path: Path, home_form: str
) -> None:
    """HERMES_HOME unset, equal to $HOME/.hermes, or that with a trailing slash:
    the default store and the account fallback are one path, and it is probed once.

    The searched-paths report is the probe ledger: a path listed twice is a
    store stat-ed twice (main searched $HOME/.hermes/tools twice before the
    search-once dedupe landed).
    """
    hermes_home: str | None = None
    if home_form == "default":
        hermes_home = str(tmp_path / "home" / ".hermes")
    elif home_form == "default-slash":
        hermes_home = str(tmp_path / "home" / ".hermes") + "/"
    default_store = tmp_path / "home" / ".hermes" / "tools"

    run = _ask(tmp_path, hermes_home=hermes_home, runtime_dir=None)

    assert run.returncode == 1
    listing = run.stderr.splitlines()[2:]
    for path in _store_globs(default_store):
        assert listing.count(f"  {path}") == 1, run.stderr


def test_compose_env_reports_the_miss_once_with_the_searched_paths(tmp_path: Path) -> None:
    """hermes_compose_env is what the git-hook chain runs; its failure is the
    resolver's report, printed exactly once (callers no longer echo their own
    one-line copy)."""
    run = _ask(tmp_path, hermes_home=None, runtime_dir=None, function="hermes_compose_env")

    assert run.returncode == 1
    assert run.stderr.count("no bootstrap Python found; run setup-hermes.sh") == 1
    assert (
        "  " + str(tmp_path / "home" / ".hermes" / "tools" / "python-*" / "bin" / "python3")
        in run.stderr
    )


QUIET = {"HERMES_BOOTSTRAP_QUIET": "1"}


def test_quiet_knob_silences_a_total_miss_for_probe_callers(tmp_path: Path) -> None:
    """A probe caller treats a miss as a routine outcome and reports the rc
    itself; for it the resolver returns 1 and says nothing (card t_b788fce3:
    the searched-paths report fired mid-run on run_tests.sh's store probe and
    read as a fatal setup failure even though the run fell back to a
    different store)."""
    runtime_store = tmp_path / "runtime-store"
    runtime_store.mkdir()

    run = _ask(tmp_path, hermes_home=None, runtime_dir=runtime_store, extra_env=QUIET)

    assert run.returncode == 1
    assert run.stdout == ""
    assert run.stderr == ""


def test_quiet_knob_changes_nothing_on_a_hit(tmp_path: Path) -> None:
    """The knob silences the miss report only; a hit still prints the
    interpreter on stdout with an empty stderr."""
    store_python = _make_store_interpreter(tmp_path / "home" / ".hermes" / "tools", "3.12.11")

    run = _ask(tmp_path, hermes_home=None, runtime_dir=None, extra_env=QUIET)

    assert run.returncode == 0, run.stderr
    assert Path(run.stdout.strip()) == store_python
    assert run.stderr == ""


def _bash_function(text: str, name: str) -> str:
    """Body of a top-level ``name() {`` (or ``name() (``) shell function."""
    start = re.search(rf"^{re.escape(name)}\(\) [({{]$", text, re.MULTILINE)
    assert start, f"{name}() not found at top level"
    end = re.search(r"^[)}]$", text[start.end():], re.MULTILINE)
    assert end, f"end of {name}() not found"
    return text[start.end():start.end() + end.start()]


def test_run_tests_store_probe_asks_the_resolver_to_stay_quiet() -> None:
    """scripts/run_tests.sh probes stores through _store_has_pins, where a
    store with no interpreters is a normal outcome both callers fall back
    from — that call site must pass HERMES_BOOTSTRAP_QUIET=1 on the resolver
    line. _pm_store is NOT quiet: its miss ends the run, so the report earns
    its place there."""
    text = (REPO / "scripts" / "run_tests.sh").read_text(encoding="utf-8")

    probe = _bash_function(text, "_store_has_pins")
    resolver_lines = [line for line in probe.splitlines() if "hermes_bootstrap_python" in line]
    assert len(resolver_lines) == 1, probe
    assert "HERMES_BOOTSTRAP_QUIET=1" in resolver_lines[0], resolver_lines[0]
    assert "HERMES_RUNTIME_DIR=" in resolver_lines[0], resolver_lines[0]

    assert "HERMES_BOOTSTRAP_QUIET" not in _bash_function(text, "_pm_store")


def test_real_callers_never_set_the_quiet_knob() -> None:
    """The report stays verbatim for every real caller: none of the activation
    chain's files sets HERMES_BOOTSTRAP_QUIET, so their misses still print the
    headline and the searched list. The loud default itself is pinned by the
    report tests above (a total miss, and hermes_compose_env)."""
    for rel in ("activate", "scripts/_activation.sh", "scripts/relock.sh",
                "scripts/ci/local_step.sh", "scripts/run-in-hermes-env"):
        text = (REPO / rel).read_text(encoding="utf-8")
        setters = [line for line in text.splitlines()
                   if not line.lstrip().startswith("#")
                   and re.search(r"\bHERMES_BOOTSTRAP_QUIET=", line)]
        assert not setters, f"{rel} sets the quiet knob: {setters}"
