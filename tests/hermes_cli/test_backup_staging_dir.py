"""``updates.backup_staging_dir``: update backups on a dedicated volume, loudly or not at all.

A full ``hermes update`` backup stages a whole-home snapshot (stage dir, ``.partial``
archive, ``snapshot.db`` copy) beside its output zip. On a root volume without headroom
that staging is what fills ``/`` (ENOSPC, 2026-12-06). The config key points every byte
at another volume; when that destination is unusable the update aborts before changing
anything — falling back to ``<HERMES_HOME>/backups`` would write to the exact disk the
configuration exists to protect.
"""
import errno
import os
import sqlite3
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from hermes_cli import backup
from hermes_cli.backup_staging import BackupStagingUnavailable

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _home(root: Path) -> Path:
    root.mkdir(parents=True)
    (root / "skills").mkdir()
    (root / "skills" / "note.md").write_text("a skill", encoding="utf-8")
    db = sqlite3.connect(root / "state.db")
    db.execute("CREATE TABLE t (v TEXT)")
    db.execute("INSERT INTO t VALUES ('row')")
    db.commit()
    db.close()
    return root


def _configure(monkeypatch, value):
    monkeypatch.setattr("hermes_cli.config.load_config",
                        lambda: {"updates": {"backup_staging_dir": value}}, raising=True)


def _isolated_walk(monkeypatch):
    monkeypatch.setattr(backup, "_collect_external_entries", lambda: ([], []))


def test_configured_staging_dir_honored(tmp_path, monkeypatch):
    home = _home(tmp_path / "home")
    nas = tmp_path / "nas"
    nas.mkdir()
    _configure(monkeypatch, str(nas))
    _isolated_walk(monkeypatch)

    out = backup.create_pre_update_backup(hermes_home=home, keep=5)

    assert out is not None and out.parent == nas and out.name.startswith("pre-update-")
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert "state.db" in archive.namelist()
    assert out.stat().st_mode & 0o077 == 0, "backup archives must be owner-only"
    # Nothing lands on the Hermes-home volume: not a final zip, not a stage, not even the dir.
    assert not (home / "backups").exists()
    assert list(nas.glob(".hermes-backup-stage-*")) == []


def test_default_empty_keeps_home_backups_dir(tmp_path, monkeypatch):
    home = _home(tmp_path / "home")
    _configure(monkeypatch, "")
    _isolated_walk(monkeypatch)

    out = backup.create_pre_update_backup(hermes_home=home, keep=5)

    assert out is not None and out.parent == home / "backups"


def test_missing_staging_dir_aborts_with_zero_home_writes(tmp_path, monkeypatch):
    home = _home(tmp_path / "home")
    nas = tmp_path / "nas-missing"  # never created: an unmounted volume looks exactly like this
    _configure(monkeypatch, str(nas))
    _isolated_walk(monkeypatch)

    with pytest.raises(BackupStagingUnavailable, match=str(nas)):
        backup.create_pre_update_backup(hermes_home=home, keep=5)

    assert not nas.exists(), "the code must not paper over a missing volume by creating it"
    assert not (home / "backups").exists()


@pytest.mark.platforms("posix")
def test_unwritable_staging_dir_aborts_with_zero_home_writes(tmp_path, monkeypatch):
    home = _home(tmp_path / "home")
    nas = tmp_path / "nas"
    nas.mkdir()
    nas.chmod(0o500)  # exists, mounted, read-only to us: NFS with a squashed export
    _configure(monkeypatch, str(nas))
    _isolated_walk(monkeypatch)
    try:
        with pytest.raises(BackupStagingUnavailable, match=str(nas)):
            backup.create_pre_update_backup(hermes_home=home, keep=5)
        assert list(nas.iterdir()) == [], "a refused destination must be left exactly as found"
    finally:
        nas.chmod(0o700)
    assert not (home / "backups").exists()


def test_exdev_publish_still_atomic(tmp_path, monkeypatch):
    """A rename that answers EXDEV still publishes atomically: copy + fsync + unlink."""
    home = _home(tmp_path / "home")
    nas = tmp_path / "nas"
    nas.mkdir()
    _configure(monkeypatch, str(nas))
    _isolated_walk(monkeypatch)

    real_replace = os.replace
    exdev_calls = []

    def fake_replace(src, dst, *args, **kwargs):
        # EXDEV is what crossing a mount boundary looks like to os.replace.
        if Path(src).parent != Path(dst).parent:
            exdev_calls.append((str(src), str(dst)))
            raise OSError(errno.EXDEV, "cross-device link or mount", str(src))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fake_replace)
    out = backup.create_pre_update_backup(hermes_home=home, keep=5)

    assert out is not None and exdev_calls, "the cross-device path must actually have run"
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert "state.db" in archive.namelist()
    assert {p.name for p in nas.iterdir()} == {out.name}, "no temp or stage may survive"
    assert out.stat().st_mode & 0o077 == 0
    assert not (home / "backups").exists()


_ABANDON_SCRIPT = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from hermes_cli.backup_staging import staged_backup_file
with staged_backup_file(Path(sys.argv[2]), sys.argv[3]) as payload:
    Path(payload).write_bytes(b"abandoned stage payload")
    print("STAGE " + str(Path(payload).parent), flush=True)
    print("READY", flush=True)
    time.sleep(300)
"""


def _abandon_stage(directory: Path, name: str) -> Path:
    """A SIGKILLed mid-write backup: marked stage, kernel lease released by death."""
    directory.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-c", _ABANDON_SCRIPT, str(_REPO_ROOT),
                             str(directory), name], stdout=subprocess.PIPE, text=True)
    stage_line = proc.stdout.readline()
    assert stage_line.startswith("STAGE "), stage_line
    assert "READY" in proc.stdout.readline()
    proc.kill()
    proc.wait(timeout=15)
    return Path(stage_line.split(" ", 1)[1].strip())


def test_success_sweep_reclaims_abandoned_stages_on_both_volumes(tmp_path, monkeypatch):
    home = _home(tmp_path / "home")
    nas = tmp_path / "nas"
    _configure(monkeypatch, str(nas))

    dead_home_stage = _abandon_stage(home / "backups", "archive.partial")
    dead_nas_stage = _abandon_stage(nas, "snapshot.db")
    assert dead_home_stage.is_dir() and dead_nas_stage.is_dir()

    backup.reclaim_backup_staging_after_update(hermes_root=home)

    assert not dead_home_stage.exists()
    assert not dead_nas_stage.exists()


def test_backup_keep_rotation_applies_on_configured_dir(tmp_path, monkeypatch):
    home = _home(tmp_path / "home")
    nas = tmp_path / "nas"
    nas.mkdir()
    older = [nas / f"pre-update-2020-01-0{day}-000000.zip" for day in (1, 2, 3, 4)]
    for path in older:
        path.write_bytes(b"old")
    keeper = nas / "handmade-notes.zip"
    keeper.write_bytes(b"keep me")
    salvage = nas / "pre-update-2019-01-01-000000.incomplete.zip"
    salvage.write_bytes(b"salvage")
    _configure(monkeypatch, str(nas))
    _isolated_walk(monkeypatch)

    out = backup.create_pre_update_backup(hermes_home=home, keep=2)

    rotated = sorted(p.name for p in nas.glob("pre-update-*.zip")
                     if not p.name.endswith(".incomplete.zip"))
    assert out.name in rotated
    assert len(rotated) == 2, f"keep=2 must leave the newest two: {rotated}"
    assert "pre-update-2020-01-04-000000.zip" in rotated
    assert keeper.exists() and salvage.exists()


def test_full_backup_mode_propagates_abort(monkeypatch, capsys):
    """update_cmd_maint swallows ordinary backup failures (a missing backup is survivable);
    an unusable configured destination must instead abort the update."""
    from hermes_cli import update_cmd_maint as maint
    import hermes_cli.backup as backup_mod

    monkeypatch.setattr(maint, "_load_updates_cfg", dict)

    def boom(*args, **kwargs):
        raise BackupStagingUnavailable("/mnt/nope is not writable")

    monkeypatch.setattr(backup_mod, "create_pre_update_backup", boom)
    with pytest.raises(BackupStagingUnavailable):
        maint._run_full_backup()

    printed = capsys.readouterr().out.lower()
    assert "/mnt/nope" in printed and "aborted" in printed
