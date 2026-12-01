"""A plain ``hermes`` launched inside another profile's live session must run as the
default profile (card t_2e83bf2b, Evan's call 2026-11-22).

A Hermes session exports ``HERMES_HOME`` pointing at its OWN profile dir into every
command it runs (``tools.environments.local`` bridges it deliberately). Before the fix,
a bare ``hermes`` spawned from such a shell hit the "trust an exported HERMES_HOME that
points into ``profiles/``" branch of ``_apply_profile_override`` and silently adopted
the LAUNCHING session's profile — config reads, state, and skill writes all landed in
someone else's tree. The nine-profile skill sweep lost a card exactly this way: a run
meant for the default profile rewrote 18 files under ``profiles/principal-engineer/``.

The contract restored here: an exported home is a per-process PIN only when the env is
not a live session's env. Session/worker marker variables (the same per-run identity
class ``gateway_runtime_start.DAEMON_STRIPPED_ENV`` refuses to donate to a daemon —
"an inherited worker pin would retarget every later session") mark the env as
inherited; then ``-p``/``--profile`` is the ONLY selector, and with no flag the run
resolves to the default profile's own tree.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Any one of these marks the process env as belonging to a live Hermes session/worker
# run rather than a fresh operator shell or a unit environment.
INHERITED_SESSION_MARKERS = (
    "HERMES_SESSION_ID",
    "HERMES_GATEWAY_SESSION",
    "HERMES_KANBAN_TASK",
    "HERMES_DELEGATED_CHILD_CONTEXT",
    "HERMES_CRON_SESSION",
)


@pytest.fixture(autouse=True)
def _platform_home(tmp_path, monkeypatch):
    monkeypatch.setattr("hermes_constants._get_platform_default_hermes_home", lambda: tmp_path / ".hermes")


def _prepare_root(tmp_path, *, active_profile: str | None = None, profiles=()):
    hermes_root = tmp_path / ".hermes"
    hermes_root.mkdir(parents=True, exist_ok=True)
    if active_profile is not None:
        (hermes_root / "active_profile").write_text(active_profile, encoding="utf-8-sig")
    for name in profiles:
        profile_dir = hermes_root / "profiles" / name
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "config.yaml").write_text("{}\n", encoding="utf-8")  # identity marker
    return hermes_root


def _run_apply_profile_override(tmp_path, monkeypatch, *, hermes_home, argv, markers=(), extra_env=None):
    """Run _apply_profile_override in a scrubbed env; return os.environ afterwards."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    if hermes_home is not None:
        monkeypatch.setenv("HERMES_HOME", hermes_home)
    else:
        monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setattr(sys, "argv", argv)

    # Scrub everything the host test-runner env may carry so each case owns its markers.
    for var in (
        "HERMES_SUPERVISED_CHILD", "HERMES_S6_SUPERVISED_CHILD", "INVOCATION_ID",
        "HERMES_GATEWAY_EXTERNAL_SUPERVISOR", "HERMES_GATEWAY_PROFILE_PIN",
        "HERMES_PROFILE", "HERMES_PROFILE_NAME", *INHERITED_SESSION_MARKERS,
    ):
        monkeypatch.delenv(var, raising=False)
    for name in markers:
        monkeypatch.setenv(name, "1")
    for key, value in (extra_env or {}).items():
        monkeypatch.setenv(key, value)

    from hermes_cli.main import _apply_profile_override
    _apply_profile_override()
    return os.environ


@pytest.mark.parametrize("marker", INHERITED_SESSION_MARKERS)
def test_inherited_session_home_resolves_default_profile(tmp_path, monkeypatch, marker):
    """The card's test, half 1: inherited active-profile context, no -p → the DEFAULT
    profile's own tree (root config path), never the launching session's profile."""
    root = _prepare_root(tmp_path, profiles=("principal-engineer",))
    inherited_home = root / "profiles" / "principal-engineer"
    env = _run_apply_profile_override(
        tmp_path, monkeypatch,
        hermes_home=str(inherited_home),
        argv=["hermes", "config", "path"],
        markers=(marker,),
        extra_env={"HERMES_PROFILE": "principal-engineer"},
    )
    from hermes_constants import get_hermes_home

    assert env.get("HERMES_HOME") in (None, ""), (
        f"inherited session HERMES_HOME must not retarget a plain run; got {env.get('HERMES_HOME')!r}"
    )
    assert get_hermes_home().resolve() == root.resolve()
    assert get_hermes_home().resolve() != inherited_home.resolve()


def test_explicit_p_overrides_inherited_session_home(tmp_path, monkeypatch):
    """The card's test, half 2: same inherited env, `-p other` → THAT profile's path.
    An explicit selector always wins, marker env or not."""
    root = _prepare_root(tmp_path, profiles=("principal-engineer", "other"))
    env = _run_apply_profile_override(
        tmp_path, monkeypatch,
        hermes_home=str(root / "profiles" / "principal-engineer"),
        argv=["hermes", "-p", "other", "config", "path"],
        markers=("HERMES_SESSION_ID",),
    )
    assert env.get("HERMES_HOME") == str(root / "profiles" / "other")


def test_explicit_p_without_markers_unaffected(tmp_path, monkeypatch):
    """Control: -p with a clean env keeps resolving exactly as before."""
    root = _prepare_root(tmp_path, profiles=("work",))
    env = _run_apply_profile_override(
        tmp_path, monkeypatch,
        hermes_home=None,
        argv=["hermes", "-p", "work", "config", "path"],
        markers=(),
    )
    assert env.get("HERMES_HOME") == str(root / "profiles" / "work")


def test_deliberate_home_pin_without_markers_still_trusted(tmp_path, monkeypatch):
    """Control (#22502 / child-process contract, unchanged): a HERMES_HOME pin in an env
    WITHOUT session markers stays trusted — unit files, wrapper scripts, and a detached
    gateway pass the home with no session residue and must keep working."""
    root = _prepare_root(tmp_path, profiles=("work",))
    pinned = root / "profiles" / "work"
    env = _run_apply_profile_override(
        tmp_path, monkeypatch,
        hermes_home=str(pinned),
        argv=["hermes", "config", "path"],
        markers=(),
    )
    assert env.get("HERMES_HOME") == str(pinned)


def test_inherited_identity_vars_scrubbed_with_home(tmp_path, monkeypatch):
    """Identity travels with the home: a plain run re-homed to the default profile must
    not keep reporting the launching profile via HERMES_PROFILE/HERMES_PROFILE_NAME —
    board writes and status lines would carry the wrong author (the mark_seen() shape)."""
    root = _prepare_root(tmp_path, profiles=("principal-engineer",))
    env = _run_apply_profile_override(
        tmp_path, monkeypatch,
        hermes_home=str(root / "profiles" / "principal-engineer"),
        argv=["hermes", "config", "path"],
        markers=("HERMES_SESSION_ID",),
        extra_env={"HERMES_PROFILE": "principal-engineer", "HERMES_PROFILE_NAME": "principal-engineer"},
    )
    assert not env.get("HERMES_PROFILE")
    assert not env.get("HERMES_PROFILE_NAME")


def test_inherited_home_still_follows_sticky_active_profile(tmp_path, monkeypatch):
    """An inherited run still honours the HOST-level sticky selection (``hermes profile
    use``): that is an explicit user choice on disk, not per-process inheritance. With
    no sticky file the run lands on default; with one, it lands on the sticky profile."""
    root = _prepare_root(tmp_path, active_profile="work", profiles=("principal-engineer", "work"))
    env = _run_apply_profile_override(
        tmp_path, monkeypatch,
        hermes_home=str(root / "profiles" / "principal-engineer"),
        argv=["hermes", "gateway", "run"],
        markers=("HERMES_KANBAN_TASK",),
    )
    assert env.get("HERMES_HOME") == str(root / "profiles" / "work")


def test_supervised_slot_pin_without_session_markers_survives(tmp_path, monkeypatch):
    """Regression control: the s6 default-slot gateway exports HERMES_HOME pinned to a
    profile dir plus its supervision marker — no session markers — and keeps its pin."""
    root = _prepare_root(tmp_path, active_profile="chaos", profiles=("gateway-slot", "chaos"))
    env = _run_apply_profile_override(
        tmp_path, monkeypatch,
        hermes_home=str(root / "profiles" / "gateway-slot"),
        argv=["hermes", "gateway", "run"],
        markers=(),
        extra_env={"HERMES_S6_SUPERVISED_CHILD": "1"},
    )
    assert env.get("HERMES_HOME") == str(root / "profiles" / "gateway-slot")
