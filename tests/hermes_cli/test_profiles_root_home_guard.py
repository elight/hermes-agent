"""The profiles container (``<root>/profiles``) is never a Hermes home.

Incident (kanban t_f8003eef): a worker spawned with ``HERMES_HOME=<root>/profiles``
let ``initialize_home()`` materialize the home skeleton inside the profile
container; six directories (hooks, image_cache, logs, memories, sessions,
skills) accreted identity and were served as profiles. The whole CLI boot path
must refuse the container instead of mkdir'ing inside it — including the
import-time scratch hook and the skills hub, which created bare ``cache/``,
``logs/`` and ``skills/`` there even after the six names were tombstoned.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import config as cfg
from hermes_cli.config_home import HomeInitializationError
from hermes_constants import (
    apply_scratch_tmp_env,
    get_scratch_dir,
    mkdir_under_hermes_home,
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


# ── Acceptance (2): the normal CLI boot path with a poisoned spawn env ──────

_REPO_ROOT = str(Path(__file__).resolve().parents[2])


def test_poisoned_cli_boot_creates_nothing_under_profiles(tmp_path):
    """``HERMES_HOME=<root>/profiles hermes skills list`` must refuse, not mkdir.

    Subprocess, real boot: the import-time scratch export and the skills-hub
    directory setup both used to materialize ``cache/``, ``logs/`` and
    ``skills/`` straight into the container before any config-load guard could
    fire.
    """
    fake_home = tmp_path / "fakehome"
    root = fake_home / ".hermes"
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

    survivors = _entries_under(profiles)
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
