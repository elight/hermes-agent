"""kanban-board-pause state-file format: envelope reads, legacy migration, fail-safe.

Covers the 2026-11-28 incident (board ``island-of-misfit-cards``): an estate-wide
plugin push made the plugin write/require an envelope
(``{"version": 1, "updated_at", "boards"}``) while a long-lived process still
running the pre-envelope writer kept clearing the pause list in the legacy bare
dialect — and the new validator read the bare ``{}`` as corrupt, failing
``/kanban-resume`` live. The permanent rule: the reader accepts N and N-1
permanently (mixed generations are steady state), migrations rewrite forward
atomically, and unrecognizable state keeps the fail-safe (paused) with the file
path in the error.

The plugin module is imported by path (no gateway, no discovery — the state
layer is pure; the dispatcher gate is exercised through ``_paused_set``, the
exact function the gate wrap calls per tick). ``HERMES_KANBAN_HOME`` is pinned
to the test's tmp_path, which ``_state_path`` resolves lazily per call.

GREEN::

    scripts/run_tests.sh tests/plugins/test_kanban_board_pause_state.py

RED — the same file at the base commit, where ``local-plugins/kanban-board-pause``
does not exist yet; every test fails at import with "plugin source missing",
so a missing source directory cannot produce a false green::

    mv local-plugins/kanban-board-pause{,.off}
    scripts/run_tests.sh tests/plugins/test_kanban_board_pause_state.py
    mv local-plugins/kanban-board-pause{.off,}
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType

import pytest

PLUGIN_SRC = (
    Path(__file__).resolve().parents[2] / "local-plugins" / "kanban-board-pause"
)

LEGACY_BOARDS = {
    "island-of-misfit-cards": {
        "paused_at": "2026-11-27T20:11:04+00:00",
        "reason": "provider swap",
    },
    "__all__": {"paused_at": "2026-11-27T21:02:31+00:00", "reason": None},
}


def _plugin_module() -> ModuleType:
    """The plugin, imported by path (real file, no package discovery)."""
    assert PLUGIN_SRC.is_dir(), f"plugin source missing: {PLUGIN_SRC}"
    spec = importlib.util.spec_from_file_location(
        "kanban_board_pause_under_test", PLUGIN_SRC / "__init__.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def kbp(tmp_path, monkeypatch) -> ModuleType:
    """Fresh plugin instance whose state file lives under this test's tmp_path."""
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    return _plugin_module()


@pytest.fixture
def state_file(kbp, tmp_path) -> Path:
    path = kbp._state_path()
    # sanity: the pinned kanban home took effect, so nothing here can touch a real board
    assert path == tmp_path / "kanban-board-pause" / "paused.json"
    return path


def plant(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- current format ---------------------------------------------------------


def test_missing_file_is_nothing_paused(kbp):
    assert kbp._load_boards() == {}
    assert kbp._paused_set() == set()


def test_save_then_load_roundtrip_is_an_envelope(kbp, state_file):
    kbp._save_boards({"board-a": {"paused_at": "x", "reason": None}})
    on_disk = json.loads(state_file.read_text(encoding="utf-8"))
    assert on_disk["version"] == kbp.STATE_VERSION
    assert on_disk["boards"] == {"board-a": {"paused_at": "x", "reason": None}}
    assert isinstance(on_disk["updated_at"], str)
    assert kbp._load_boards() == {"board-a": {"paused_at": "x", "reason": None}}


def test_envelope_v1_reads_without_rewriting(kbp, state_file):
    envelope = {
        "version": 1,
        "updated_at": "2026-11-28T00:00:00+00:00",
        "boards": LEGACY_BOARDS,
    }
    plant(state_file, json.dumps(envelope))
    before = state_file.read_text(encoding="utf-8")
    assert kbp._load_boards() == LEGACY_BOARDS
    # a current-version read must not churn the file
    assert state_file.read_text(encoding="utf-8") == before


# --- legacy v0 (bare boards dict) -------------------------------------------


def test_legacy_bare_dict_reads_and_is_rewritten_to_envelope(kbp, state_file):
    plant(state_file, json.dumps(LEGACY_BOARDS))
    assert kbp._load_boards() == LEGACY_BOARDS
    on_disk = json.loads(state_file.read_text(encoding="utf-8"))
    assert on_disk["version"] == 1
    assert on_disk["boards"] == LEGACY_BOARDS
    assert "updated_at" in on_disk
    # the rewritten file is itself readable at the current version (idempotent)
    assert kbp._load_boards() == LEGACY_BOARDS


def test_incident_shape_empty_bare_dict_reads_and_migrates(kbp, state_file):
    # The exact shape that broke /kanban-resume on 2026-11-28: the v0 writer
    # cleared the list, leaving a bare {} that the v1 validator called corrupt.
    plant(state_file, "{}")
    assert kbp._load_boards() == {}
    assert kbp._paused_set() == set()
    on_disk = json.loads(state_file.read_text(encoding="utf-8"))
    assert on_disk == {**on_disk, "version": 1, "boards": {}}


def test_gate_sees_legacy_state_as_paused_not_corrupt(kbp, state_file):
    plant(state_file, json.dumps({"board-a": {"paused_at": "x", "reason": None}}))
    assert kbp._paused_set() == {"board-a"}


def test_resume_command_on_legacy_state_writes_envelope(kbp, state_file, monkeypatch):
    monkeypatch.setattr(kbp, "_known_boards", lambda: {"board-a": "Board A"})
    plant(state_file, json.dumps({"board-a": {"paused_at": "x", "reason": None}}))
    out = kbp._run_command("resume", "board-a")
    assert "Resumed kanban board 'board-a'" in out
    on_disk = json.loads(state_file.read_text(encoding="utf-8"))
    assert on_disk["version"] == 1
    assert on_disk["boards"] == {}


def test_pause_command_writes_the_envelope(kbp, state_file, monkeypatch):
    monkeypatch.setattr(kbp, "_known_boards", lambda: {"board-a": "Board A"})
    out = kbp._run_command("pause", "board-a")
    assert "Paused kanban board 'board-a'" in out
    on_disk = json.loads(state_file.read_text(encoding="utf-8"))
    assert on_disk["version"] == 1
    assert list(on_disk["boards"]) == ["board-a"]


# --- migration safety --------------------------------------------------------


def test_migration_never_deletes_state_and_survives_write_failure(kbp, state_file):
    if os.geteuid() == 0:
        pytest.skip("read-only directory permissions do not apply to root")
    plant(state_file, json.dumps(LEGACY_BOARDS))
    before = state_file.read_text(encoding="utf-8")
    state_file.parent.chmod(0o500)  # readable, not writable: the rewrite must fail soft
    try:
        assert kbp._load_boards() == LEGACY_BOARDS  # read still succeeds
    finally:
        state_file.parent.chmod(0o700)
    # the original legacy file survives untouched — no delete, no partial write
    assert state_file.exists()
    assert state_file.read_text(encoding="utf-8") == before


def test_version_key_with_dict_value_fails_safe_never_reads_as_v0(kbp, state_file):
    # v0 is detected STRUCTURALLY: a bare boards mapping has no top-level
    # "version" key at all. A present "version" key always means the envelope
    # dialect, so a dict-valued "version" is unrecognizable — failing safe
    # (paused) beats guessing it is a v0 slug and silently mis-attributing
    # pause state (review round 1, 2026-11-30).
    text = json.dumps(
        {
            "version": {"paused_at": "x", "reason": None},
            "boards": {"paused_at": "y", "reason": None},
        }
    )
    plant(state_file, text)
    with pytest.raises(ValueError) as caught:
        kbp._load_boards()
    assert str(state_file) in str(caught.value)
    assert kbp._paused_set() == {"__all__"}
    assert state_file.read_text(encoding="utf-8") == text


# --- explicit-version envelopes (review round 1, 2026-11-30) -----------------
# The bug these pin: a one-step migration lookup keyed on the file's own
# "version" accepted {"version":0,"boards":X}, ran the *bare-dict* v0->v1
# migration on the whole envelope, and silently dropped X from the pause set
# (under-pause — the one failure mode the ESTOP doctrine forbids) while
# rewriting the file nested. Explicit envelope versions outside
# 1..STATE_VERSION must fail safe; v0 lives only in the structural dialect.


@pytest.mark.parametrize(
    "envelope",
    [
        # the exact review-probe shape: explicit version 0 with real boards
        {"version": 0, "updated_at": "x", "boards": LEGACY_BOARDS},
        {"version": 0, "boards": {"board-a": {"paused_at": "x", "reason": None}}},
        {"version": -1, "boards": {}},
        {"version": True, "boards": {}},  # bool is not an int version
        {"version": "1", "boards": {}},  # string is not an int version
        {"version": 1},  # in-range version but no boards object
    ],
)
def test_explicit_version_envelope_not_1_to_current_fails_safe(
    kbp, state_file, envelope
):
    text = json.dumps(envelope)
    plant(state_file, text)
    with pytest.raises(ValueError) as caught:
        kbp._load_boards()
    assert str(state_file) in str(caught.value)  # recovery path in the error
    assert kbp._paused_set() == {"__all__"}  # never under-pause
    # the reader never re-wraps/nests a file it does not understand
    assert state_file.read_text(encoding="utf-8") == text


# --- the chain runs stepwise (bump-recipe proof) ------------------------------


def _fake_v1_to_v2(envelope: dict) -> dict:
    """Stand-in for the migration a future v2 bump would register."""
    return {
        "version": 2,
        "updated_at": envelope["updated_at"],
        "boards": envelope["boards"],
    }


def test_migration_chain_runs_stepwise_v0_through_v2(kbp, state_file, monkeypatch):
    """A bare v0 file must walk the FULL chain 0->1->2, never one step.

    This is the card's "a format bump carries a version number plus a reader
    that accepts N-1" requirement: with STATE_VERSION=2 and a registered
    v1->v2 step, the oldest dialect still reaches the current shape, every
    board survives, and the on-disk rewrite is the v2 envelope.
    """
    monkeypatch.setattr(kbp, "STATE_VERSION", 2)
    monkeypatch.setattr(
        kbp, "_MIGRATIONS", {0: kbp._migrate_v0_to_v1, 1: _fake_v1_to_v2}
    )
    plant(state_file, json.dumps(LEGACY_BOARDS))
    assert kbp._load_boards() == LEGACY_BOARDS  # every board survives the chain
    on_disk = json.loads(state_file.read_text(encoding="utf-8"))
    assert on_disk["version"] == 2
    assert on_disk["boards"] == LEGACY_BOARDS


def test_v1_envelope_steps_to_v2_when_current_is_2(kbp, state_file, monkeypatch):
    monkeypatch.setattr(kbp, "STATE_VERSION", 2)
    monkeypatch.setattr(
        kbp, "_MIGRATIONS", {0: kbp._migrate_v0_to_v1, 1: _fake_v1_to_v2}
    )
    plant(
        state_file,
        json.dumps({"version": 1, "updated_at": "t", "boards": LEGACY_BOARDS}),
    )
    assert kbp._load_boards() == LEGACY_BOARDS
    on_disk = json.loads(state_file.read_text(encoding="utf-8"))
    assert on_disk["version"] == 2
    assert on_disk["boards"] == LEGACY_BOARDS


def test_missing_migration_step_fails_safe(kbp, state_file, monkeypatch):
    # STATE_VERSION=2 but no 1->2 step registered: the chain stops and the
    # reader must fail safe, not hand back a v1-shaped "migrated" answer.
    monkeypatch.setattr(kbp, "STATE_VERSION", 2)
    monkeypatch.setattr(kbp, "_MIGRATIONS", {0: kbp._migrate_v0_to_v1})
    text = json.dumps(LEGACY_BOARDS)
    plant(state_file, text)
    with pytest.raises(ValueError) as caught:
        kbp._load_boards()
    assert str(state_file) in str(caught.value)
    assert kbp._paused_set() == {"__all__"}
    assert state_file.read_text(encoding="utf-8") == text


def test_broken_migration_step_output_fails_safe(kbp, state_file, monkeypatch):
    # A migration that returns garbage (not the promised N+1 envelope) is a
    # reader bug; it must fail safe and leave the file untouched, not write
    # the garbage forward.
    monkeypatch.setattr(kbp, "STATE_VERSION", 2)
    monkeypatch.setattr(
        kbp, "_MIGRATIONS", {0: kbp._migrate_v0_to_v1, 1: lambda env: {"nope": True}}
    )
    text = json.dumps(LEGACY_BOARDS)
    plant(state_file, text)
    with pytest.raises(ValueError) as caught:
        kbp._load_boards()
    assert str(state_file) in str(caught.value)
    assert kbp._paused_set() == {"__all__"}
    assert state_file.read_text(encoding="utf-8") == text


# --- fail-safe doctrine -------------------------------------------------------


@pytest.mark.parametrize(
    "junk",
    [
        "not json {{{",
        json.dumps([1, 2, 3]),
        json.dumps({"boards": "not-a-dict"}),
        json.dumps({"version": 2, "updated_at": "x", "boards": {}}),  # future format
    ],
)
def test_unrecognizable_state_fails_safe_as_paused_with_path_in_error(
    kbp, state_file, junk
):
    plant(state_file, junk)
    with pytest.raises(ValueError) as caught:
        kbp._load_boards()
    assert str(state_file) in str(caught.value)  # recovery path is IN the error
    assert kbp._paused_set() == {
        "__all__"
    }  # dispatch holds; never "pause unknown = go"
    assert (
        state_file.read_text(encoding="utf-8") == junk
    )  # reader never clobbers what it can't parse


def test_corrupt_state_command_error_names_the_path(kbp, state_file, monkeypatch):
    monkeypatch.setattr(kbp, "_known_boards", lambda: {"board-a": "Board A"})
    plant(state_file, "not json {{{")
    with pytest.raises(kbp.BoardPauseError) as caught:
        kbp._run_command("resume", "")
    assert str(state_file) in str(caught.value)
