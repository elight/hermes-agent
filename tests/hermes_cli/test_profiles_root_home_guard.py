"""The profiles container (``<root>/profiles``) is never a Hermes home.

Incident (kanban t_f8003eef): a worker spawned with ``HERMES_HOME=<root>/profiles``
let ``initialize_home()`` materialize the home skeleton inside the profile
container; six directories (hooks, image_cache, logs, memories, sessions,
skills) accreted identity and were served as profiles. The whole CLI boot path
must refuse the container instead of mkdir'ing inside it — including the
import-time scratch hook and the skills hub, which created bare ``cache/``,
``logs/`` and ``skills/`` there even after the six names were tombstoned.
Review round 2 widened the door to its other frames: the dependency-home
resolver (boot-bootstrap install lock → ``installs/``), the detached
default-plugins child (``logs/`` + ``cache/`` after CLI exit), and leftover
container children that used to waive the named-home check.
"""

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import config as cfg
from hermes_cli.config_home import HomeInitializationError
from hermes_constants import (
    ProfilesRootContainerError,
    apply_scratch_tmp_env,
    get_scratch_dir,
    mkdir_under_hermes_home,
    profiles_root_refusal,
)

# Repair guidance is part of the contract: a refusal that only names a path
# sends the next engineer hunting. These substrings must appear in every
# container refusal.
_GUIDANCE = ("profiles container", "HERMES_HOME")


@pytest.fixture()
def poisoned(tmp_path, monkeypatch):
    """A synthetic account root whose profiles container is the active home.

    Mirrors the incident: ``<root>/.hermes`` is the account root, and
    ``HERMES_HOME`` was leaked as the ``profiles`` container itself.
    """
    home = tmp_path / ".hermes"
    profiles = home / "profiles"
    profiles.mkdir(parents=True)
    (home / "config.yaml").write_text("persona: hermes\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(profiles))
    return profiles


@pytest.fixture()
def poisoned_custom(tmp_path, monkeypatch):
    """The same poison on a custom Hermes root *outside* ``$HOME/.hermes``.

    Review round 2 (t_8f8033d8): the boot-bootstrap install record and the
    detached default-plugins child resolve via ``pm.environments.
    dependency_home_root()``, whose custom-root rule returns ``HERMES_HOME``
    itself whenever the path is not a named-profile shape — for a poisoned
    custom root that IS the container, so the boot lock mkdir'd
    ``installs/`` and the child created ``logs/`` + ``cache/`` inside it.
    Only this fixture's shape (root not under the native home) exercises
    that rule; the ``poisoned`` fixture resolves back to the native root.
    """
    native = tmp_path / "native-home"  # $HOME: no .hermes underneath it
    root = tmp_path / "acct"  # custom Hermes root, marker file makes it a home
    profiles = root / "profiles"
    profiles.mkdir(parents=True)
    (root / "config.yaml").write_text("persona: hermes\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(native))
    monkeypatch.setenv("HERMES_HOME", str(profiles))
    return profiles


def _entries_under(profiles: Path) -> set[str]:
    return {p.name for p in profiles.iterdir()}


def test_ensure_hermes_home_refuses_profiles_root_and_creates_nothing(poisoned):
    with pytest.raises(HomeInitializationError) as excinfo:
        cfg.ensure_hermes_home()

    message = str(excinfo.value)
    for hint in _GUIDANCE:
        assert hint in message, f"refusal lacks repair guidance {hint!r}: {message}"

    # The container must come back untouched: no skeleton, no SOUL.md seed.
    assert _entries_under(poisoned) == set()


def test_mkdir_under_hermes_home_refuses_profiles_root(poisoned):
    with pytest.raises(OSError) as excinfo:
        mkdir_under_hermes_home(poisoned)

    message = str(excinfo.value)
    for hint in _GUIDANCE:
        assert hint in message, f"refusal lacks repair guidance {hint!r}: {message}"
    assert _entries_under(poisoned) == set()


def test_mkdir_under_hermes_home_refuses_container_child_with_container_guidance(poisoned):
    """A poisoned boot must never advise creating a profile inside the container.

    ``hermes_logging.setup_logging`` and ``skills_hub.ensure_hub_dirs`` mkdir
    ``<container>/logs`` and ``<container>/skills`` at boot; those children
    shape-match as named profile homes, and the named-profile assert answered
    ``Create the profile explicitly before using it.`` — repair advice that
    creates the very junk profile (``profiles/logs``) this guard hunts
    (t_f8003eef). Under a poisoned boot the only advice is the container's.
    """
    from hermes_constants import ProfilesRootContainerError

    for child in ("logs", "skills/.hub"):  # direct and deep container-derived targets
        with pytest.raises(ProfilesRootContainerError) as excinfo:
            mkdir_under_hermes_home(poisoned / child)

        message = str(excinfo.value)
        for hint in _GUIDANCE:
            assert hint in message, f"refusal lacks repair guidance {hint!r}: {message}"
        assert "Create the profile explicitly" not in message, (
            f"container-derived path got junk-profile advice: {message}"
        )
    assert _entries_under(poisoned) == set()


def test_deleted_profile_guidance_unchanged_outside_poisoned_boot(tmp_path, monkeypatch):
    """Precision: the named-profile message must survive everywhere but a poisoned boot.

    A live worker's home is ``<root>/profiles/worker`` — acting on a *deleted*
    sibling's subtree must keep the tombstone advice verbatim, so ``-p`` flows
    and tombstone guidance cannot regress with the container guard.
    """
    from hermes_constants import mark_named_profile_deleted

    home = tmp_path / ".hermes"
    profiles = home / "profiles"
    worker = profiles / "worker"
    worker.mkdir(parents=True)
    (worker / "config.yaml").write_text("persona: worker\n", encoding="utf-8")
    ghost = profiles / "ghost"
    ghost.mkdir()
    mark_named_profile_deleted(ghost)
    monkeypatch.setenv("HERMES_HOME", str(worker))

    with pytest.raises(FileNotFoundError) as excinfo:
        mkdir_under_hermes_home(ghost / "logs")
    message = str(excinfo.value)
    assert "Named profile home does not exist" in message, message
    assert "Create the profile explicitly" in message, message
    assert not (ghost / "logs").exists()


def test_mkdir_under_hermes_home_still_creates_under_a_real_named_profile(tmp_path, monkeypatch):
    """Precision: the guard must refuse the container, not everything shaped like it."""
    home = tmp_path / ".hermes"
    worker = home / "profiles" / "worker"
    worker.mkdir(parents=True)
    (worker / "config.yaml").write_text("persona: worker\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(worker))

    made = mkdir_under_hermes_home(worker / "logs" / "curator")
    assert made.is_dir()


def test_mkdir_under_hermes_home_allows_an_unrelated_directory_named_profiles(tmp_path):
    """A custom home that merely happens to be called ``profiles`` is not a container."""
    target = tmp_path / "data" / "profiles" / "deep"
    made = mkdir_under_hermes_home(target)
    assert made.is_dir()


def test_scratch_dir_refuses_profiles_root(poisoned):
    scratch = get_scratch_dir(home=poisoned, prune=False)
    assert scratch == poisoned / "cache" / "scratch"
    assert not scratch.exists()
    assert _entries_under(poisoned) == set()


def test_scratch_tmp_env_does_not_retarget_to_profiles_root(poisoned):
    env = {"HERMES_HOME": str(poisoned)}
    assert apply_scratch_tmp_env(env) is False
    assert "TMPDIR" not in env
    assert _entries_under(poisoned) == set()


def test_ensure_hub_dirs_refuses_profiles_root(poisoned):
    from tools import skills_hub

    with pytest.raises(OSError):
        skills_hub.ensure_hub_dirs()
    assert _entries_under(poisoned) == set()


def test_scratch_prune_log_refuses_profiles_root(poisoned):
    from hermes_constants_scratch import _open_prune_log

    log = poisoned / "logs" / "scratch-prune.log"
    _open_prune_log(log)  # best-effort: must fall back to the module logger
    assert not log.parent.exists()
    assert _entries_under(poisoned) == set()


# ── Review round 2 (t_8f8033d8): the dependency-home and detached-child legs ─

def test_dependency_home_root_refuses_container_outside_native_home(poisoned_custom):
    """``dependency_home_root()`` must never hand back the container.

    Its custom-root rule returns ``HERMES_HOME`` itself for any path that is
    not a named-profile shape — poisoned ``<root>/profiles`` included — and
    every install-state writer builds on it. The refusal has to come from the
    resolver so *all* its call sites (boot lock, plugin child, venv sync,
    plugin state) refuse at once.
    """
    from pm.environments import dependency_home_root, install_state_dir, installs_root

    for fn, args in (
        (dependency_home_root, ()),
        (installs_root, ()),
        (install_state_dir, (Path(_REPO_ROOT),)),
    ):
        with pytest.raises(ProfilesRootContainerError) as excinfo:
            fn(*args)
        message = str(excinfo.value)
        for hint in _GUIDANCE:
            assert hint in message, f"refusal lacks repair guidance {hint!r}: {message}"
    assert _entries_under(poisoned_custom) == set()


def test_boot_bootstrap_record_path_refuses_container_and_maybe_run_stays_quiet(
    poisoned_custom, monkeypatch
):
    """The boot-lock leg of every CLI boot must not mkdir ``installs/`` in the container.

    ``main.py`` calls ``maybe_run_boot_bootstrap()`` before dispatch; the
    record lock used to ``mkdir(parents=True)`` its path under
    ``dependency_home_root()`` — the container under poison. The single
    public boot entry may log, but must never raise (gateway/serve/CLI boot
    contract) and must leave the container untouched.
    """
    from hermes_cli import boot_bootstrap as bb

    monkeypatch.setattr(bb, "current_install_identity", lambda _root: "0" * 40)

    with pytest.raises(ProfilesRootContainerError):
        bb.record_path(Path(_REPO_ROOT))

    bb.maybe_run_boot_bootstrap(Path(_REPO_ROOT))  # must not raise
    assert "installs" not in _entries_under(poisoned_custom)


def test_default_plugins_child_refuses_container_before_mkdir(poisoned_custom, monkeypatch):
    """The detached installer child must refuse the container by itself.

    It resolves its own root at child start and used to ``mkdir``
    ``<container>/logs`` (its log file) and ``<container>/cache`` (the run
    result) *after* the CLI had already exited — invisible to a survivors
    check that only ran at exit.
    """
    from hermes_cli import default_plugins as _dp
    from hermes_cli.default_plugins_ensure import _run_child

    def _refuse(**_kwargs):  # never reached on green bytes; guards the red run
        return {"installed": [], "owed": []}

    monkeypatch.setattr(_dp, "install_and_record", _refuse)
    handlers_before = list(logging.root.handlers)
    try:
        with pytest.raises(ProfilesRootContainerError):
            _run_child(run_id="poison-unit")
    finally:
        # A red run's logging.basicConfig() leaves a FileHandler on the root
        # logger pointing into tmp_path; do not leak it to sibling tests.
        for handler in list(logging.root.handlers):
            if handler not in handlers_before:
                logging.root.removeHandler(handler)
                handler.close()
    assert _entries_under(poisoned_custom) == set()


def test_poisoned_boot_refuses_container_child_that_already_exists(poisoned):
    """Review round 2, defect B: a leftover child must not waive the guard.

    ``assert_named_profile_home_live`` ran its container check only on the
    missing/deleted branch, so with ``<container>/logs`` left on disk (the
    round-1 state, or PE's fixture ``fhG``) mkdir of a *new* child sailed
    through and created ``<container>/sessions``. The container conjunct is
    about *where the path lives*, not whether the named home exists — it must
    run before the existence gate.
    """
    (poisoned / "logs").mkdir()

    with pytest.raises(ProfilesRootContainerError) as excinfo:
        mkdir_under_hermes_home(poisoned / "logs" / "sessions")
    message = str(excinfo.value)
    for hint in _GUIDANCE:
        assert hint in message, f"refusal lacks repair guidance {hint!r}: {message}"
    assert "Create the profile explicitly" not in message, message
    assert not (poisoned / "logs" / "sessions").exists()
    assert _entries_under(poisoned) == {"logs"}


# ── Acceptance (2): the normal CLI boot path with a poisoned spawn env ──────

_REPO_ROOT = str(Path(__file__).resolve().parents[2])


def test_ensure_cli_maps_container_refusal_to_exit_4(poisoned, monkeypatch, capsys):
    """The foreground `default-plugins ensure --json` CLI branch for a
    container refusal: exit ENSURE_EXIT_SKIPPED (4), one ⚠ refusal on
    stderr, NO JSON line on stdout, no trace-back.

    In-process with a raising ensure_defaults (offline subprocess boots
    short-circuit to 'skipped' before the resolver, so the branch is not
    reachably poison-triggered across a process boundary). The JSON
    SUCCESS contract of this same branch is pinned by
    test_default_plugins_ensure.py's subprocess cases — round-3 rework
    once broke exactly that by misplacing this except clause, and that
    suite is what caught it.
    """
    from hermes_cli import default_plugins_ensure as dpe

    def boom(**kwargs):
        raise ProfilesRootContainerError(profiles_root_refusal(poisoned))

    monkeypatch.setattr("hermes_cli.default_plugins.ensure_defaults", boom)
    rc = dpe.main(["ensure", "--json"])
    captured = capsys.readouterr()
    assert rc == dpe.ENSURE_EXIT_SKIPPED == 4
    assert "profiles container" in captured.err
    assert "HERMES_HOME" in captured.err
    assert "Traceback" not in captured.out + captured.err
    assert captured.out.strip() == ""  # refusals never emit a JSON line


def test_poisoned_cli_boot_creates_nothing_under_profiles(tmp_path):
    """``HERMES_HOME=<root>/profiles hermes skills list`` must refuse, not mkdir.

    Subprocess, real boot: the import-time scratch export and the skills-hub
    directory setup both used to materialize ``cache/``, ``logs/`` and
    ``skills/`` straight into the container before any config-load guard could
    fire.

    Review round 2 (t_8f8033d8): the account root deliberately does NOT live
    under ``$HOME/.hermes`` — with the fixture home under ``$HOME`` the
    dependency-home resolver folds the poison back onto the native root and
    every install-state leg looks clean, which is exactly how the round-1 e2e
    missed the ``installs/`` (boot lock) and ``logs/``/``cache/`` (detached
    default-plugins child) leaks. The child starts detached from the CLI and
    writes ~2 s *after* the CLI exits, so the survivors check settles for a
    bounded window instead of sampling once at exit.
    """
    fake_home = tmp_path / "fakehome"  # $HOME: no .hermes under it
    fake_home.mkdir()
    root = tmp_path / "acct"  # custom Hermes root outside the native home
    profiles = root / "profiles"
    profiles.mkdir(parents=True)
    (root / "config.yaml").write_text("persona: hermes\n", encoding="utf-8")

    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(fake_home),
        "USER": os.environ.get("USER", "hermes-test"),
        "LOGNAME": os.environ.get("USER", "hermes-test"),
        "HERMES_HOME": str(profiles),
        "PYTHONPATH": _REPO_ROOT,
        # The boot-bootstrap leg only runs when git reports an identity;
        # trust any checkout so the poisoned boot is exercised (not skipped)
        # even when CI runs as a different uid than the repo owner.
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": "*",
    }
    env.pop("TMPDIR", None)  # must stay unset: the boot scratch hook is a suspect
    proc = subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", "skills", "list"],
        cwd=str(fake_home),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    deadline = time.monotonic() + 6.0
    while True:
        survivors = _entries_under(profiles)
        if survivors or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    assert survivors == set(), f"boot materialized {sorted(survivors)} under the profiles container"
    combined = proc.stdout + proc.stderr
    assert "profiles container" in combined, (
        f"boot neither refused loudly nor said why (exit {proc.returncode}):\n{combined[-2000:]}"
    )
    # Review round 1 (t_8f8033d8): boot legs that mkdir container children
    # (<container>/logs, <container>/skills) used to answer with the named-profile
    # advice right after the correct refusal — an operator following it creates a
    # junk profile inside the poisoned container. One refusal, one repair.
    assert "Create the profile explicitly" not in combined, (
        "poisoned boot advised creating a profile inside the container, "
        f"contradicting the container refusal:\n{combined[-2000:]}"
    )
    assert "Traceback" not in combined, f"refusal surfaced as a raw trace-back:\n{combined[-2000:]}"
    assert proc.returncode != 0, "poisoned boot must exit non-zero"
