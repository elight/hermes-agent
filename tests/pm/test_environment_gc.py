"""Install-environment generation GC (``pm/environment_gc.py``).

Superseded generations under ``installs/<key>/environments/*`` and the side environments under
``installs/<key>/test-environment/*`` pile up forever for every checkout other than the one
running ``hermes pm gc`` (23 of them held 10.4 GB on the fleet host, ops prune 2026-12-06).
The sweep is the worktree-rule safety bar: idle past the age bound by the NEWEST file mtime,
no kernel lease held, no live process cwd/fd inside, never the generation a live selection
record (facts.json / active.json) names, and the removal is a trash-move — the bytes stay
under ``installs/.trash`` until a later pass purges them.

The liveness and lease probes are injected here so the unit suite proves the decision table
without racing real processes; the production defaults are the same /proc scanner the worktree
sweep uses and the runtime_state lease probe.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from pm.environment_gc import (
    DEFAULT_TRASH_RETENTION_SECONDS,
    sweep_environment_generations,
)

DAY = 86400
HOUR = 3600
NOW = 1_800_000_000.0  # fixed clock; every mtime in these fixtures is set relative to it
KEY_A = "a" * 16
KEY_B = "b" * 16


def _age(path: Path, seconds: float, *, now: float = NOW) -> None:
    stamp = now - seconds
    for entry in sorted(path.rglob("*"), reverse=True):
        os.utime(entry, (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp), follow_symlinks=False)


def _gen(parent: Path, name: str, *, lease_managed: bool, age_seconds: float) -> Path:
    """A generation directory: a venv-shaped tree, optionally lease-stamped, aged uniformly."""
    gen = parent / name
    (gen / "venv" / "lib").mkdir(parents=True)
    (gen / "venv" / "pyvenv.cfg").write_text("home = /x\n", encoding="utf-8")
    (gen / "venv" / "lib" / "site.py").write_text("#\n", encoding="utf-8")
    if lease_managed:
        (gen / ".lease-managed").touch()
    _age(gen, age_seconds)
    return gen


def _install(installs: Path, key: str) -> Path:
    state = installs / key
    (state / "environments").mkdir(parents=True)
    (state / "test-environment").mkdir(parents=True)
    return state


def _select(state: Path, *env_gens: Path) -> None:
    """Write facts.json selecting the first gen; later gens go in the ``previous`` history."""
    rows = [{"environment": str(gen / "venv")} for gen in env_gens]
    fact = {**rows[0], "version": "3.13", "previous": rows[1:]}
    (state / "facts.json").write_text(
        json.dumps({"schema": 1, "packages": {"venv": fact}}), encoding="utf-8")


def _select_testenv(state: Path, gen: Path) -> None:
    (state / "test-environment" / "active.json").write_text(
        json.dumps({"generation": gen.name}), encoding="utf-8")


def _dead(paths):
    return {}  # injected "nothing is running in there" probe


def _unheld(generation):
    return False  # injected "no process leases this" probe


def _sweep(installs: Path, **kw):
    kw.setdefault("now", NOW)
    kw.setdefault("live_check", _dead)
    kw.setdefault("lease_check", _unheld)
    return sweep_environment_generations(installs, **kw)


def test_idle_unreferenced_generations_move_to_trash(tmp_path):
    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    stale_env = _gen(state / "environments", "e" * 32, lease_managed=True, age_seconds=3 * DAY)
    stale_te = _gen(state / "test-environment", "gen-" + "c" * 32, lease_managed=False,
                    age_seconds=3 * DAY)

    result = _sweep(installs)

    assert not stale_env.exists() and not stale_te.exists()
    assert sorted(Path(p).name for p in result.moved) == sorted([
        f"{KEY_A}-environments-{stale_env.name}", f"{KEY_A}-test-environment-{stale_te.name}"])
    # Trash-move, not deletion: the bytes survive under installs/.trash until a purge pass.
    trashed = list((installs / ".trash").rglob("pyvenv.cfg"))
    assert len(trashed) == 2 and all(p.is_file() for p in trashed)


def test_selected_and_previous_generations_are_never_touched(tmp_path):
    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    selected = _gen(state / "environments", "s" * 32, lease_managed=True, age_seconds=30 * DAY)
    previous = _gen(state / "environments", "p" * 32, lease_managed=True, age_seconds=30 * DAY)
    superseded = _gen(state / "environments", "x" * 32, lease_managed=True, age_seconds=30 * DAY)
    _select(state, selected, previous)
    active_te = _gen(state / "test-environment", "gen-" + "a" * 32, lease_managed=False,
                     age_seconds=30 * DAY)
    stale_te = _gen(state / "test-environment", "gen-" + "d" * 32, lease_managed=False,
                    age_seconds=30 * DAY)
    _select_testenv(state, active_te)

    result = _sweep(installs)

    assert selected.is_dir() and previous.is_dir(), "live selection records name these"
    assert active_te.is_dir(), "active.json names the live test-environment generation"
    assert not superseded.exists() and not stale_te.exists()
    assert len(result.moved) == 2


def test_generation_with_fresh_files_is_kept(tmp_path):
    """Age is the NEWEST file mtime: one fresh file anywhere re-pins the whole generation."""
    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    idle = _gen(state / "environments", "i" * 32, lease_managed=True, age_seconds=3 * DAY)
    busy = _gen(state / "environments", "b" * 32, lease_managed=True, age_seconds=3 * DAY)
    fresh = busy / "venv" / "just_written.tmp"
    fresh.write_text("x", encoding="utf-8")
    os.utime(fresh, (NOW - HOUR, NOW - HOUR))  # touched one hour after the fixed clock

    result = _sweep(installs)

    assert busy.is_dir(), "one fresh file re-pins the whole generation"
    assert [Path(p).name for p in result.moved] == [f"{KEY_A}-environments-{idle.name}"]


def test_pre_lease_environment_generation_is_conservatively_kept(tmp_path):
    """No ``.lease-managed`` marker means no lease protection ever existed for that tree; the
    pre-lease doctrine (runtime_state.collect_generations) keeps them, and this sweep agrees.
    Side environments never carry the marker, so their gate is name + age + liveness only."""
    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    unmarked = _gen(state / "environments", "u" * 32, lease_managed=False, age_seconds=30 * DAY)
    marked = _gen(state / "environments", "m" * 32, lease_managed=True, age_seconds=30 * DAY)
    side = _gen(state / "test-environment", "gen-" + "d" * 32, lease_managed=False,
                age_seconds=30 * DAY)

    result = _sweep(installs)

    assert unmarked.is_dir() and not marked.exists() and not side.exists()
    assert len(result.moved) == 2


@pytest.mark.parametrize(("live", "lease"), [
    pytest.param(True, False, id="live-process-cwd-or-fd-inside"),
    pytest.param(False, True, id="kernel-lease-held"),
])
def test_live_or_leased_generation_is_kept(tmp_path, live, lease):
    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    gen = _gen(state / "environments", "g" * 32, lease_managed=True, age_seconds=30 * DAY)

    result = sweep_environment_generations(
        installs, now=NOW,
        live_check=(lambda paths: {str(paths[0]): [4242]} if live else {}),
        lease_check=(lambda generation: lease))

    assert gen.is_dir() and not result.moved


def test_state_locked_by_another_process_is_skipped(tmp_path):
    from pm.filesystem import lock_fd

    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    gen = _gen(state / "environments", "g" * 32, lease_managed=True, age_seconds=30 * DAY)
    fd = os.open(state / ".install.lock", os.O_CREAT | os.O_RDWR, 0o600)
    assert lock_fd(fd, wait=False)
    try:
        result = _sweep(installs)
        assert gen.is_dir() and not result.moved
    finally:
        os.close(fd)
    # Lock released: the next pass reclaims it.
    assert len(_sweep(installs).moved) == 1 and not gen.exists()


def test_unreadable_selection_records_keep_the_whole_install(tmp_path):
    """A corrupt facts.json or active.json proves nothing about what is selected: keep."""
    installs = tmp_path / "installs"
    broken = _install(installs, KEY_A)
    gen_a = _gen(broken / "environments", "a" * 32, lease_managed=True, age_seconds=30 * DAY)
    (broken / "facts.json").write_text("{not json", encoding="utf-8")
    other = _install(installs, KEY_B)
    gen_b = _gen(other / "test-environment", "gen-" + "c" * 32, lease_managed=False,
                 age_seconds=30 * DAY)
    (other / "test-environment" / "active.json").write_text("{} missing", encoding="utf-8")

    result = _sweep(installs)

    assert gen_a.is_dir() and gen_b.is_dir() and not result.moved


def test_non_install_and_dot_directories_are_never_candidates(tmp_path):
    """Only ``install_key``-shaped state dirs are swept: the uv cache, the shared lease dir and
    other tool entries under ``installs/`` can hold look-alike trees and are never install state."""
    installs = tmp_path / "installs"
    stale = NOW - 30 * DAY
    for name in ("uv-cache", "leases", "npm-pm", "hindsight-tool"):
        sibling = installs / name / "environments" / ("e" * 32)
        (sibling / "venv").mkdir(parents=True)
        (sibling / ".lease-managed").touch()
        for path in sorted((installs / name).rglob("*"), reverse=True):
            os.utime(path, (stale, stale), follow_symlinks=False)
    keep = installs / ".trash"
    keep.mkdir(parents=True)

    result = _sweep(installs)

    assert not result.moved
    assert all((installs / name).is_dir() for name in ("uv-cache", "leases", "npm-pm"))
    assert keep.is_dir()


def test_expired_trash_batches_are_purged_fresh_ones_kept(tmp_path):
    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    gen = _gen(state / "environments", "g" * 32, lease_managed=True, age_seconds=30 * DAY)
    _sweep(installs)
    assert not gen.exists()
    batch = next((installs / ".trash").iterdir())
    # Aging the batch stamp is what time does to it; a retention-old batch dies on the next pass.
    expired = (installs / ".trash" / time.strftime(
        "%Y%m%dT%H%M%SZ", time.gmtime(NOW - DEFAULT_TRASH_RETENTION_SECONDS - DAY)))
    batch.rename(expired)
    fresh_batch = installs / ".trash" / "not-a-timestamp"
    fresh_batch.mkdir()

    purged = _sweep(installs)

    assert [p.name for p in purged.purged] == [expired.name]
    assert not expired.exists() and fresh_batch.is_dir()
    assert not purged.moved


def test_dry_run_reports_without_moving_anything(tmp_path):
    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    gen = _gen(state / "environments", "g" * 32, lease_managed=True, age_seconds=30 * DAY)

    result = _sweep(installs, dry_run=True)

    assert gen.is_dir() and not (installs / ".trash").exists()
    assert [Path(p).name for p in result.moved] == [f"{KEY_A}-environments-{gen.name}"]


def test_swept_generation_lease_directory_is_cleaned(tmp_path):
    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    gen = _gen(state / "environments", "g" * 32, lease_managed=True, age_seconds=30 * DAY)
    leases = state / "leases" / "environments" / gen.name
    leases.mkdir(parents=True)
    (leases / "abandoned-unlocked-lease").touch()

    _sweep(installs)

    assert not gen.exists() and not leases.exists()


def test_cmd_gc_sweeps_and_reports(tmp_path, monkeypatch, capsys):
    """Wiring: ``hermes pm gc`` sweeps installs_root() and prints the trash outcome. Every
    store path is redirected into tmp_path so the command never reads the developer's real
    install state."""
    installs = tmp_path / "installs"
    state = _install(installs, KEY_A)
    gen = _gen(state / "environments", "g" * 32, lease_managed=True, age_seconds=30 * DAY)

    calls: list[dict] = []
    from pm import cli
    from pm import environments
    from pm import paths

    def fake_sweep(target, **kw):
        calls.append({"target": target, **kw})
        return _sweep(target, **kw)

    monkeypatch.setattr(cli, "_gc_store", lambda store, facts: (0, 0))
    monkeypatch.setattr(environments, "installs_root", lambda: installs)
    monkeypatch.setattr(paths, "writable_store_root", lambda: tmp_path / "store")
    monkeypatch.setattr(paths, "repo_root", lambda: tmp_path / "no-checkout")
    monkeypatch.setattr("pm.environment_gc.sweep_environment_generations", fake_sweep)

    assert cli.cmd_gc(None) == 0
    out = capsys.readouterr().out
    assert calls == [{"target": installs}]
    assert "moved 1" in out and "trash" in out
    assert not gen.exists() and (installs / ".trash").is_dir()
