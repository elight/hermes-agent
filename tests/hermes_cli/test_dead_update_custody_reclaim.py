"""A dead-pid custody must not be held hostage by an inherited lock descriptor forever.

2026-11-20: an update died leaving a marker whose pid was dead, but the checkout kernel lock was
still held — its ``pass_fds`` descriptor (CLOEXEC cleared) had survived a re-exec inside one of the
long-lived runtimes the update had restarted. Every reader answered ``held`` forever (the wedge the
card calls "refused as held, never reclaimed") while the completion tail SIGTERMed the gateway fleet
on every launch, ~26-minute cadence. ``held`` that outlives its owner is not custody: when EVERY
observable descriptor of the checkout lock belongs to a process that predates the marker, none of
them can be the update's tree (a descriptor cannot be inherited from a later process), so the dead
marker is reclaimed — and the reclaim announces itself loudly.

These tests run the real mechanism: a real child process holding a real flock on the real checkout
lock path, with a real ``/proc`` scan for descriptor provenance.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import update_lock

pytestmark = pytest.mark.platforms("linux")

_HOLDER_SCRIPT = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
if not int(sys.argv[3]):
    # pass_fds donates an INHERITABLE descriptor (CLOEXEC cleared); PEP 446 makes Python's own
    # opens the opposite class, so an orphan-class holder must clear the bit explicitly.
    os.set_inheritable(fd, True)
fcntl.flock(fd, fcntl.LOCK_EX)
open(sys.argv[2], "w").write("ready")
import time
time.sleep(120)
"""


def _checkout(tmp_path) -> Path:
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    return root


def _spawn_holder(lock_path: Path, ready: Path, cloexec: bool = False):
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", _HOLDER_SCRIPT,
         str(lock_path), str(ready), "1" if cloexec else "0"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 20
    while not ready.exists():
        if time.time() > deadline or child.poll() is not None:
            pytest.fail("lock-holder child never acquired the flock")
        time.sleep(0.05)
    return child


def _write_dead_marker(tmp_path, started_at: int) -> Path:
    marker = tmp_path / "update.json"
    # Pid 1 (init): never this test's process; ``_pid_alive`` is pinned dead below.
    marker.write_text(f"1\n{started_at}\n", encoding="utf-8")
    return marker


@pytest.fixture()
def dead_owner(monkeypatch):
    """Pin the process-liveness probe: the marker's owner is dead whatever the pid says."""
    monkeypatch.setattr(update_lock, "_pid_alive", lambda pid: False)


@pytest.mark.parametrize("cloexec_holder", [False, True], ids=["inherited-class-fd", "cloexec-fd"])
def test_dead_custody_verdict_follows_the_descriptor_ancestry(tmp_path, dead_owner, capsys,
                                                              cloexec_holder):
    """A non-CLOEXEC holder predating the marker ⇒ proven orphan ⇒ reclaimed (the card's named
    test). A CLOEXEC holder is invisible to the orphan proof — an unknown holder keeps today's
    conservative ``held`` — so the same scenario must NOT reclaim."""
    root = _checkout(tmp_path)
    lock_path = update_lock.checkout_lock_path(root)
    holder = _spawn_holder(lock_path, tmp_path / "ready", cloexec=cloexec_holder)
    try:
        # started_at one hour in the future: the freshly spawned holder necessarily predates it,
        # exactly the ancestry fact the orphan proof tests (a holder cannot predate the marker
        # unless it cannot be the update's child).
        marker = _write_dead_marker(tmp_path, int(time.time()) + 3600)
        assert update_lock.checkout_lock_held(root), "holder child did not hold the checkout lock"
        verdict = update_lock._reclaim_dead(marker, root)
        err = capsys.readouterr().err
        if cloexec_holder:
            assert verdict == "held", "an unobservable holder must keep the conservative verdict"
            assert marker.exists()
            assert "reclaimed" not in err
        else:
            assert verdict == "reclaimed", "a lock whose only holders predate the dead marker " \
                                           "cannot be held by the update's tree"
            assert not marker.exists(), "the reclaimed custody must not keep refusing updates"
            assert "Update custody reclaimed" in err, "a reclaim is loud, never silent"
            assert "hermes gateway restart" in err, "the announcement names the remedy"
    finally:
        holder.terminate()
        holder.wait(timeout=10)


def test_holder_younger_than_the_marker_is_plausibly_the_update_tree(tmp_path, dead_owner):
    """The completion child of a live-then-killed update holds the lock and started AFTER the
    marker: ancestry cannot disprove custody, so ``held`` stands — the reclaim never eats a
    running update's lock."""
    root = _checkout(tmp_path)
    lock_path = update_lock.checkout_lock_path(root)
    marker = _write_dead_marker(tmp_path, int(time.time()) - 60)  # long-running update
    holder = _spawn_holder(lock_path, tmp_path / "ready")
    try:
        assert update_lock._reclaim_dead(marker, root) == "held"
        assert marker.exists(), "a holder that could be the update's child must not be reclaimed"
    finally:
        holder.terminate()
        holder.wait(timeout=10)


def test_held_custody_past_the_completion_ceiling_expires(tmp_path, dead_owner, capsys):
    """The 2026-11-20 incident shape: the holder is a runtime systemd (not the update) restarted
    AFTER the marker started — ancestry cannot disprove it — and the dead marker has been refusing
    updates for a week. Bounded completion work cannot hold a lock that long: custody expires and
    the reclaim says so loudly. Without this the wedge is forever."""
    root = _checkout(tmp_path)
    lock_path = update_lock.checkout_lock_path(root)
    marker = _write_dead_marker(tmp_path, int(time.time()) - 7 * 24 * 3600)  # wedged since Nov 17
    holder = _spawn_holder(lock_path, tmp_path / "ready")  # the restarted runtime, young holder
    try:
        assert update_lock._reclaim_dead(marker, root) == "reclaimed"
        assert not marker.exists()
        err = capsys.readouterr().err
        assert "Update custody expired" in err and "hermes gateway restart" in err
    finally:
        holder.terminate()
        holder.wait(timeout=10)


def test_no_holder_means_dead_marker_is_still_held_until_the_lock_clears(tmp_path, dead_owner,
                                                                         capsys):
    """Regression pin for the pre-existing conservative rule: with the lock file present but
    nobody holding it, the marker is reclaimed silently as before (no orphan proof needed)."""
    root = _checkout(tmp_path)
    update_lock.checkout_lock_path(root).touch()  # exists, unheld
    marker = _write_dead_marker(tmp_path, int(time.time()) - 60)
    assert update_lock._reclaim_dead(marker, root) == "reclaimed"
    assert not marker.exists()
    assert capsys.readouterr().err == "", "the silent reclaim must stay silent"
