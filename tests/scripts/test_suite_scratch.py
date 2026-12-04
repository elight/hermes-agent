"""Suite scratch-root selection and garbage collection (t_766f760e).

The parallel suite mints GB-class scratch per attempt and deletes it at teardown.
Forced onto the root disk that churn swung free space by gigabytes in minutes and
fed the hermes-vm ENOSPC crash-park storms; runs killed mid-suite leaked their
scratch permanently. ``scripts/suite_scratch.py`` owns the answers: put scratch on
tmpfs when the host can afford it, guard the disk-backed fallback by measured free
space, and garbage-collect other attempts' stale roots (and the legacy single-uid
roots) by prefix, never foreign directories.

All tests are host-independent: mount/meminfo reads, ``/var/tmp`` presence, the
system temp dir and ``statvfs`` are all pinned by fixtures.
"""

from __future__ import annotations

import os
import stat as stat_module
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import suite_scratch


def _fake_statvfs(free_bytes: int, total_bytes: int):
    def _sv(path):
        return SimpleNamespace(f_frsize=4096, f_bsize=4096,
                               f_blocks=total_bytes // 4096,
                               f_bavail=free_bytes // 4096)
    return _sv


@pytest.fixture
def arms(monkeypatch, tmp_path):
    """Neutral host: fake system temp (disk-backed), fake meminfo (plenty), fake
    mounts (nothing tmpfs), generous free space, no ``/var/tmp`` branch.

    Tests dial individual arms from here; defaults make ``scratch_root()`` land in
    ``<fake temp>/hermes-pytest-<uid>`` deterministically on every host.
    """
    fake_temp = tmp_path / "fake-sys-temp"
    fake_temp.mkdir()
    mounts = tmp_path / "mounts"
    mounts.write_text("/dev/sda1 / ext4 rw,relatime 0 0\n")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 32000000 kB\nMemAvailable: 25000000 kB\n")
    monkeypatch.setattr(suite_scratch.tempfile, "gettempdir", lambda: str(fake_temp))
    monkeypatch.setattr(suite_scratch, "MOUNTS_FILE", mounts)
    monkeypatch.setattr(suite_scratch, "MEMINFO_FILE", meminfo)
    monkeypatch.setattr(os, "statvfs", _fake_statvfs(50 * 1024**3, 140 * 1024**3))
    real_isdir = os.path.isdir
    monkeypatch.setattr(os.path, "isdir",
                        lambda p: False if str(p) == "/var/tmp" else real_isdir(p))
    for var in (suite_scratch.ROOT_ENV, suite_scratch.POLICY_ENV, suite_scratch.MIN_FREE_ENV):
        monkeypatch.delenv(var, raising=False)
    return SimpleNamespace(fake_temp=fake_temp, mounts=mounts, meminfo=meminfo)


class TestScratchRootSelection:
    def test_tmpfs_is_preferred_when_the_host_can_afford_it(self, arms, tmp_path, monkeypatch):
        tmpfs_temp = tmp_path / "fake-tmpfs"
        tmpfs_temp.mkdir()
        arms.mounts.write_text(f"tmpfs {tmpfs_temp} tmpfs rw,nosuid,nodev,relatime 0 0\n"
                               "/dev/sda1 / ext4 rw,relatime 0 0\n")
        monkeypatch.setattr(suite_scratch.tempfile, "gettempdir", lambda: str(tmpfs_temp))
        root = suite_scratch.scratch_root()
        assert root == tmpfs_temp / suite_scratch.root_name()
        assert root.is_dir()

    def test_disk_backed_system_temp_falls_to_the_disk_root(self, arms, monkeypatch):
        fake_disk = arms.fake_temp / "fake-var-tmp"
        fake_disk.mkdir()
        monkeypatch.setattr(suite_scratch, "DISK_TEMP_ROOT", str(fake_disk))
        root = suite_scratch.scratch_root()
        assert root == fake_disk / suite_scratch.root_name()

    def test_root_is_per_uid_on_posix(self, arms):
        r1 = suite_scratch.scratch_root()
        import scripts.suite_scratch as ss
        if not hasattr(os, "getuid"):
            pytest.skip("per-uid naming is a POSIX concern")
        assert r1.name == f"hermes-pytest-{os.getuid()}"

    def test_policy_disk_forces_the_disk_arm_over_tmpfs(self, arms, monkeypatch):
        monkeypatch.setenv(suite_scratch.POLICY_ENV, "disk")
        fake_disk = arms.fake_temp / "fake-var-tmp"
        fake_disk.mkdir()
        monkeypatch.setattr(suite_scratch, "DISK_TEMP_ROOT", str(fake_disk))
        root = suite_scratch.scratch_root()
        assert root == fake_disk / suite_scratch.root_name()

    def test_policy_tmpfs_refuses_a_non_tmpfs_host(self, arms, monkeypatch):
        monkeypatch.setenv(suite_scratch.POLICY_ENV, "tmpfs")
        with pytest.raises(RuntimeError, match="tmpfs"):
            suite_scratch.scratch_root()

    def test_env_override_wins_and_skips_selection(self, arms, tmp_path, monkeypatch):
        override = tmp_path / "gate-scratch"
        monkeypatch.setenv(suite_scratch.ROOT_ENV, str(override))
        assert suite_scratch.scratch_root() == override
        assert override.is_dir()

    def test_env_override_still_refuses_a_full_disk(self, arms, tmp_path, monkeypatch):
        override = tmp_path / "gate-scratch"
        monkeypatch.setenv(suite_scratch.ROOT_ENV, str(override))
        monkeypatch.setenv(suite_scratch.MIN_FREE_ENV, "999999999")
        with pytest.raises(RuntimeError, match="free"):
            suite_scratch.scratch_root()

    def test_unknown_policy_is_a_usage_error(self, arms, monkeypatch):
        monkeypatch.setenv(suite_scratch.POLICY_ENV, "nonsense")
        with pytest.raises(RuntimeError, match="nonsense"):
            suite_scratch.scratch_root()


class TestTmpfsOk:
    def test_true_for_roomy_executable_tmpfs(self, arms):
        arms.mounts.write_text(f"tmpfs {arms.fake_temp} tmpfs rw,nosuid,nodev 0 0\n")
        assert suite_scratch.tmpfs_scratch_ok(arms.fake_temp / "x") is True

    def test_false_when_noexec(self, arms):
        arms.mounts.write_text(f"tmpfs {arms.fake_temp} tmpfs rw,noexec,nosuid 0 0\n")
        assert suite_scratch.tmpfs_scratch_ok(arms.fake_temp) is False

    def test_false_when_disk_backed(self, arms):
        assert suite_scratch.tmpfs_scratch_ok(arms.fake_temp) is False

    def test_false_when_meminfo_unreadable(self, arms):
        # Fail-closed: without proof RAM can absorb the churn, scratch stays on disk.
        arms.mounts.write_text(f"tmpfs {arms.fake_temp} tmpfs rw 0 0\n")
        arms.meminfo.write_text("")
        arms.meminfo.chmod(0)
        try:
            assert suite_scratch.tmpfs_scratch_ok(arms.fake_temp) is False
        finally:
            arms.meminfo.chmod(stat_module.S_IRWXU)

    def test_false_when_mem_available_is_low(self, arms):
        arms.mounts.write_text(f"tmpfs {arms.fake_temp} tmpfs rw 0 0\n")
        arms.meminfo.write_text("MemAvailable: 1000000 kB\n")  # 1 GB
        assert suite_scratch.tmpfs_scratch_ok(arms.fake_temp) is False

    def test_mount_line_octal_escapes_are_decoded(self, arms):
        arms.mounts.write_text("tmpfs /weird\\040dir tmpfs rw 0 0\n")
        assert suite_scratch.tmpfs_scratch_ok(Path("/weird dir/deeper")) is True


class TestFreeGuard:
    def test_no_guard_when_the_root_is_tmpfs(self, arms, monkeypatch):
        arms.mounts.write_text(f"tmpfs {arms.fake_temp} tmpfs rw 0 0\n")
        monkeypatch.setenv(suite_scratch.MIN_FREE_ENV, "999999999")
        assert suite_scratch.scratch_free_guard_error(arms.fake_temp) is None

    def test_guard_fires_below_the_minimum_on_disk(self, arms, monkeypatch):
        monkeypatch.setenv(suite_scratch.MIN_FREE_ENV, "1000")
        import scripts.suite_scratch as ss
        real_sv = os.statvfs
        os.statvfs = _fake_statvfs(100 * 1024**2, 140 * 1024**3)
        try:
            err = ss.scratch_free_guard_error(arms.fake_temp)
        finally:
            os.statvfs = real_sv
        assert err is not None and "100" in err

    def test_guard_passes_above_the_minimum(self, arms, monkeypatch):
        monkeypatch.setenv(suite_scratch.MIN_FREE_ENV, "1000")
        assert suite_scratch.scratch_free_guard_error(arms.fake_temp) is None


def _aged(path: Path, hours: float) -> Path:
    """Create a directory whose whole subtree is *hours* idle (mtime-only is what
    ``_scan_subtree`` reads)."""
    path.mkdir(parents=True, exist_ok=True)
    (path / "blob").write_bytes(b"x" * 64)
    t = time.time() - hours * 3600
    for q in [path, *path.rglob("*")]:
        os.utime(q, (t, t))
    return path


class TestGarbageCollection:
    def test_stale_run_and_session_roots_go_live_ones_stay(self, arms, tmp_path):
        run_root = tmp_path / "run-root"
        _aged(run_root / "r-dead", 3)
        _aged(run_root / "r-live", 0.5)
        _aged(run_root / "b-dead", 30)
        removed = suite_scratch.gc_suite_scratch([run_root], 2.0, idle_session_hours=6.0)
        assert removed == 2
        assert (run_root / "r-live").is_dir()
        assert not (run_root / "r-dead").exists()
        assert not (run_root / "b-dead").exists()

    def test_session_bound_roots_survive_the_run_bound(self, arms, tmp_path):
        # b-* (a session's relocated basetemp) belongs to the *session* bound, not the
        # per-attempt bound: a long suite with short attempts must not lose its basetemp.
        run_root = tmp_path / "run-root"
        _aged(run_root / "r-x", 1.5)     # past the 1h run bound
        _aged(run_root / "b-y", 1.5)     # past the run bound, well inside the session bound
        removed = suite_scratch.gc_suite_scratch([run_root], 1.0, idle_session_hours=6.0)
        assert removed == 1
        assert not (run_root / "r-x").exists()
        assert (run_root / "b-y").is_dir()

    def test_foreign_directories_are_never_touched(self, arms, tmp_path):
        run_root = tmp_path / "run-root"
        _aged(run_root / "g-gardening", 500)
        _aged(run_root / "node-compile-cache", 500)
        _aged(run_root / "pytest-of-someone", 500)
        removed = suite_scratch.gc_suite_scratch([run_root], 2.0)
        assert removed == 0
        assert (run_root / "g-gardening").is_dir()
        assert (run_root / "node-compile-cache").is_dir()
        assert (run_root / "pytest-of-someone").is_dir()

    def test_legacy_single_uid_root_is_swept_by_prefix(self, arms, tmp_path):
        legacy = tmp_path / "hermes-pytest"   # the pre-per-uid shared root name
        _aged(legacy / "r-dead", 3)
        _aged(legacy / "b-dead", 30)
        _aged(legacy / "g-foreign", 30)
        removed = suite_scratch.gc_suite_scratch([legacy], 2.0)
        assert removed == 2
        assert not (legacy / "r-dead").exists() and not (legacy / "b-dead").exists()
        assert (legacy / "g-foreign").is_dir()

    def test_missing_roots_are_no_ops(self, arms, tmp_path):
        assert suite_scratch.gc_suite_scratch([tmp_path / "nope"], 2.0) == 0


class TestEmptyRootRemoval:
    def test_empty_scratch_roots_are_removed_content_full_are_kept(self, tmp_path):
        empty = tmp_path / "empty-root"
        empty.mkdir()
        full = tmp_path / "full-root"
        (full / "r-x").mkdir(parents=True)
        (full / "r-x" / "f").write_text("x")
        os.utime(full / "r-x" / "f", (time.time(), time.time()))
        n = suite_scratch.remove_empty_roots([empty, full, tmp_path / "gone"])
        assert n == 1
        assert not empty.exists() and full.is_dir()
