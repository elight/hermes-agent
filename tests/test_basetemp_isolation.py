"""pytest's basetemp must ride the suite scratch lane, never the operator's home.

Every per-test sandbox is ``<basetemp>/.../hermes_test`` and ``get_default_hermes_root()``
prefers the platform-native home whenever ``HERMES_HOME`` sits *under* it — so a basetemp
inside the home silently turns the sandbox back into the live install (#111101). And
pytest's own default lane (``/tmp/pytest-of-<user>/pytest-N``, keep-last-3, pruned only
when the *next* session starts) skips its cull for any run killed mid-suite — a wave of
killed installer/e2e sessions (~5 GiB of sandbox each) filled the RAM-backed ``/tmp`` of
hermes-vm to 91% with swap exhausted (t_c5b9d9f2). So bare runs get a routed ``b-*``
session root on the scratch lane (``scripts/suite_scratch.py``): deleted at unconfigure
on a clean exit, swept by the next run on a killed one.

The scratch root is tmpfs-backed when the host can afford it, disk-backed otherwise, with
the legacy disk-era roots swept beside it (t_766f760e). These tests pin a fake host —
fake system temp, non-tmpfs mounts, roomy disk — so they exercise the selection logic
identically on CI, on a full disk, and inside a Hermes worker session whose ambient
``TMPDIR`` lives inside the real home.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import hermes_constants
from scripts import suite_scratch
from tests import conftest as suite_conftest


@pytest.fixture(autouse=True)
def _fake_host(monkeypatch, tmp_path):
    """No real ``/var/tmp`` branch, no real tmpfs, no real free-space reading: the
    suite scratch root lands in a fake system temp under tmp_path. The tests use a
    fake native home and must not create, prune or probe anything real."""
    fake_temp = tmp_path / "fake-sys-temp"
    fake_temp.mkdir()
    mounts = tmp_path / "mounts"
    # The fake temp is declared tmpfs so selection lands here deterministically on
    # every host (roomy fake meminfo says RAM can absorb the churn).
    mounts.write_text(f"tmpfs {fake_temp} tmpfs rw,nosuid,nodev 0 0\n/dev/sda1 / ext4 rw,relatime 0 0\n")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemAvailable: 25000000 kB\n")
    monkeypatch.setattr(suite_scratch.tempfile, "gettempdir", lambda: str(fake_temp))
    monkeypatch.setattr(suite_scratch, "MOUNTS_FILE", mounts)
    monkeypatch.setattr(suite_scratch, "MEMINFO_FILE", meminfo)
    monkeypatch.setattr(suite_scratch, "DISK_TEMP_ROOT", str(tmp_path / "no-var-tmp"))

    def _roomy(path):
        return SimpleNamespace(f_frsize=4096, f_bsize=4096,
                               f_blocks=140 * 1024**3 // 4096, f_bavail=50 * 1024**3 // 4096)
    monkeypatch.setattr(os, "statvfs", _roomy)
    for var in (suite_scratch.ROOT_ENV, suite_scratch.POLICY_ENV, suite_scratch.MIN_FREE_ENV):
        monkeypatch.delenv(var, raising=False)
    return SimpleNamespace(fake_temp=fake_temp, mounts=mounts)


def _aged(root: Path, name: str, hours: float) -> Path:
    entry = root / name
    entry.mkdir(parents=True)
    (entry / "f").write_text("x", encoding="utf-8")
    t = time.time() - hours * 3600
    for p in (entry, entry / "f"):
        os.utime(p, (t, t))
    return entry


def _config_with_basetemp(given: Path | None) -> SimpleNamespace:
    return SimpleNamespace(
        _tmp_path_factory=SimpleNamespace(_given_basetemp=given),
        option=SimpleNamespace(basetemp=str(given) if given else None),
    )


def test_basetemp_inside_the_native_home_is_routed_outside_it(_fake_host, tmp_path, monkeypatch):
    native = tmp_path / "native-home"
    native.mkdir()
    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: native)
    config = _config_with_basetemp(native / ".repro")

    suite_conftest._route_basetemp_to_scratch_lane(config)

    relocated = config._tmp_path_factory._given_basetemp
    assert relocated is not None and not relocated.resolve().is_relative_to(native.resolve())
    assert config.option.basetemp == str(relocated)
    # One shared, prunable root (never a loose dir in the operator's $HOME) and gone when
    # this pytest exits; a run killed before that is swept as soon as the root is idle.
    assert relocated.parent == _fake_host.fake_temp / suite_scratch.root_name()
    assert relocated.parent != Path.home()
    suite_conftest.pytest_unconfigure(config)
    assert not relocated.exists()
    # The sandbox derived from it no longer resolves to the native root.
    monkeypatch.setenv("HERMES_HOME", str(relocated / "t0" / "hermes_test"))
    assert hermes_constants.get_default_hermes_root() == relocated / "t0" / "hermes_test"


def test_explicit_basetemp_outside_the_native_home_is_left_alone(tmp_path, monkeypatch):
    native = tmp_path / "native-home"
    native.mkdir()
    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: native)
    given = tmp_path / "elsewhere"
    config = _config_with_basetemp(given)

    suite_conftest._route_basetemp_to_scratch_lane(config)

    assert config._tmp_path_factory._given_basetemp == given
    assert config.option.basetemp == str(given)


def test_bare_run_gets_a_scratch_lane_basetemp_even_outside_the_home(_fake_host, tmp_path, monkeypatch):
    """The t_5059d17d invariant: a bare ``pytest`` run never keeps pytest's own
    keep-last-3 lane, because a run killed mid-suite skips that lane's pruning and
    its whole tree (installer/e2e: ~5 GiB) outlives it. The routed ``b-*`` root is
    deleted at unconfigure and swept by the next run otherwise."""
    native = tmp_path / "native-home"
    native.mkdir()
    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: native)
    monkeypatch.delenv("PYTEST_DEBUG_TEMPROOT", raising=False)
    config = _config_with_basetemp(None)

    suite_conftest._route_basetemp_to_scratch_lane(config)

    routed = config._tmp_path_factory._given_basetemp
    assert routed is not None and not routed.resolve().is_relative_to(native.resolve())
    assert routed.parent == _fake_host.fake_temp / suite_scratch.root_name()
    assert routed.name.startswith("b-")
    assert config.option.basetemp == str(routed)
    assert config._hermes_routed_basetemp == routed
    suite_conftest.pytest_unconfigure(config)
    assert not routed.exists()


def test_runner_temproot_lane_is_not_double_wrapped(_fake_host, tmp_path, monkeypatch):
    """The per-file runner already routes each attempt into its own ``r-*`` scratch
    root and GCs it on its own bounds; conftest must not wrap a second session root
    around it (that would move the attempt's scratch out of the runner's GC scope)."""
    native = tmp_path / "native-home"
    native.mkdir()
    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: native)
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", str(tmp_path / "r-attempt"))
    config = _config_with_basetemp(None)

    suite_conftest._route_basetemp_to_scratch_lane(config)

    assert config._tmp_path_factory._given_basetemp is None
    assert not hasattr(config, "_hermes_routed_basetemp")


def test_fallback_root_escapes_a_repo_checked_out_inside_the_native_home(_fake_host, tmp_path, monkeypatch):
    # Default install: repo at ~/.hermes/hermes-agent and TEMP under the home (Windows).
    native = tmp_path / "native-home"
    (native / "hermes-agent").mkdir(parents=True)
    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: native)
    monkeypatch.setattr(suite_conftest, "PROJECT_ROOT", native / "hermes-agent")
    monkeypatch.setattr(suite_scratch.tempfile, "gettempdir", lambda: str(native / "tmp"))
    monkeypatch.delenv("PYTEST_DEBUG_TEMPROOT", raising=False)
    config = _config_with_basetemp(None)

    suite_conftest._route_basetemp_to_scratch_lane(config)

    relocated = config._tmp_path_factory._given_basetemp
    assert relocated is not None and not relocated.resolve().is_relative_to(native.resolve())


def test_scratch_root_escapes_a_system_temp_inside_the_native_home(_fake_host, tmp_path, monkeypatch):
    # A Hermes worker session exports TMPDIR=HERMES_HOME/cache/scratch; the scratch
    # root must never extend that (it would put basetemps back inside the live home),
    # so it falls back beside the home instead — the pre-existing escape hatch.
    native = tmp_path / "native-home"
    native.mkdir()
    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: native)
    monkeypatch.setattr(suite_scratch.tempfile, "gettempdir", lambda: str(native / "cache" / "scratch"))

    root = suite_scratch.scratch_root()

    assert not root.is_relative_to(native)
    assert root.parent == native.parent  # beside the home, not inside it
    assert root.name == suite_scratch.root_name()


def test_relocation_root_sweeps_stale_suite_scratch_and_keeps_live_ones(_fake_host, tmp_path, monkeypatch):
    native = tmp_path / "native-home"
    native.mkdir()
    monkeypatch.setattr(hermes_constants, "_get_platform_default_hermes_home", lambda: native)
    root = _fake_host.fake_temp / suite_scratch.root_name()
    root.mkdir(parents=True)

    dead, live = _aged(root, "b-dead", 30), _aged(root, "b-live", 0.5)
    r_dead, r_live = _aged(root, "r-dead", 3), _aged(root, "r-live", 0.5)
    # The legacy single-uid disk root (hermes-pytest, no uid suffix) is swept too.
    legacy = tmp_path / "no-var-tmp" / "hermes-pytest"
    l_dead, l_live = _aged(legacy, "b-legacy-dead", 30), _aged(legacy, "b-legacy-live", 0.5)

    assert suite_conftest._pytest_scratch_temp_root(native) == root

    assert not dead.exists() and live.exists()
    assert not r_dead.exists() and r_live.exists()
    assert not l_dead.exists() and l_live.exists()


def test_reaper_scan_never_resolves_foreign_hermes_homes(tmp_path, monkeypatch):
    # The teardown reaper must SIGTERM only processes under *this session's* roots.
    # On a shared host every live gateway/worker advertises a HERMES_HOME inside the
    # real home; resolving those paths is wasted work that the home-I/O guard (rightly)
    # refuses. The scan pre-filters lexically and resolves only real candidates.
    import psutil

    root = tmp_path / "session-root"
    root.mkdir()
    ours = root / "home"
    ours.mkdir()
    # Lexically inside our root but resolving elsewhere: never a signal target either.
    (tmp_path / "outside-target").mkdir()
    (root / "sym-home").symlink_to(tmp_path / "outside-target")

    class _Proc:
        def __init__(self, pid, home):
            self.pid, self._home = pid, home

        def environ(self):
            return {"HERMES_HOME": self._home} if self._home else {}

    homes = [None, str(ours), str(Path.home() / ".hermes" / "profiles" / "gateway"), str(root / "sym-home")]
    monkeypatch.setattr(psutil, "process_iter",
                        lambda: iter([_Proc(900 + i, h) for i, h in enumerate(homes)]))

    _real = os.path.realpath

    def _no_foreign_resolves(path, *a, **k):
        assert not str(path).startswith(str(Path.home() / ".hermes")), \
            f"reaper resolved a foreign real-home path: {path}"
        return _real(path, *a, **k)

    monkeypatch.setattr(os.path, "realpath", _no_foreign_resolves)

    assert sorted(suite_conftest._processes_with_hermes_home_under([root])) == [901]
