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
