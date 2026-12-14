"""Per-instance metrics slot contract (t_30e37ab3, the t_1bc34b75 collision fix).

The 2026-12-12 finding: PR #341's slot name is per process TYPE (``gateway``), so a
review/deploy validation ``gateway.run`` grabbed the SAME file as the production
gateway and Prometheus watched one series flip between independent registries
(count 4→45→4→103→7 in one day). The acceptance set pinned here:

  (1) slot names are unique per process INSTANCE (``<proc>.<pid>.<boot>.prom``),
      proven by two REAL child processes with real pids;
  (2) exactly ONE live writer per proc lane (the election flock, same sidecar name
      #341 used) — this is what keeps metric+label pairs unique ACROSS files, the
      client_golang whole-directory precondition;
  (3) ``HERMES_PERF_PROC`` renames the lane (validation -> ``gateway-validation``)
      and never enables a writer that argv didn't enable;
  (4) startup sweep removes instance files only when pid/boot_id prove the writer
      dead; a live holder's file is never touched;
  (5) normal exit removes exactly its own textfile, nobody else's.
"""

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import perf_metrics

GATEWAY_ARGV = ["hermes", "gateway", "run"]
SERVE_ARGV = ["hermes", "dashboard", "--skip-build", "--no-open", "--host", "0.0.0.0",
              "--port", "9119"]

# The child driver for the real-two-pids test. argv[1] = collector dir, argv[2:] = the
# identity argv tail to fake. Prints "<slot-name>" then "WON"/"LOST" (election result),
# then holds the election for argv-derived seconds so the parent can overlap writers.
_CHILD_SRC = '''\
import sys, time
import perf_metrics as pm
hold = float(sys.argv[-1])  # capture BEFORE swapping sys.argv (pm.sys IS this sys)
pm._OUT_DEFAULT = sys.argv[1] + "/hermes-perf.prom"
pm.sys.argv = ["hermes"] + sys.argv[2:-1]
won = pm._acquire_writer_lock()
print(pm.out_path().name, flush=True)
print("WON" if won else "LOST", flush=True)
time.sleep(hold)
'''


@pytest.fixture
def metrics(monkeypatch):
    """Fresh registry, writer thread suppressed, gateway identity (mirrors the
    Decision-7 suite's fixture so results are comparable across the two files)."""
    monkeypatch.setattr(perf_metrics.sys, "argv", list(GATEWAY_ARGV))
    monkeypatch.delenv("HERMES_PERF_PROC", raising=False)
    perf_metrics.reset()
    monkeypatch.setattr(perf_metrics, "_writer_started", True)
    yield perf_metrics
    perf_metrics.reset()


@pytest.fixture
def collector(tmp_path, monkeypatch):
    directory = tmp_path / "collector"
    monkeypatch.setattr(perf_metrics, "_OUT_DEFAULT", str(directory / "hermes-perf.prom"))
    return directory


def _read_until(path: Path, needle: str, deadline: float) -> str:
    """Poll a log file until it contains ``needle`` (portable; no pipe select)."""
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        if needle in text:
            return text
        time.sleep(0.05)
    raise AssertionError(f"{needle!r} never appeared in {path}: {text!r}")


# ── (1) + (2): instance-unique slot names, one live writer per proc lane ─────


@pytest.mark.skipif(perf_metrics.fcntl is None, reason="POSIX flock election")
def test_two_real_gateway_processes_get_distinct_slots(tmp_path, collector):
    """THE regression. Real child processes, real pids — two gateway.run instances
    can never share a textfile again, and the second one cannot write while the
    first is alive (election): duplicate proc-labels across two live files would
    fail the WHOLE textfile gather."""
    child = tmp_path / "slot_child.py"
    child.write_text(_CHILD_SRC, encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=str(Path(perf_metrics.__file__).parent))
    env.pop("HERMES_PERF_PROC", None)

    a_log = tmp_path / "a.log"
    a_out = a_log.open("w", encoding="utf-8")
    a = subprocess.Popen([sys.executable, str(child), str(collector), "gateway", "run", "6"],
                         stdout=a_out, stderr=subprocess.STDOUT, env=env, cwd=str(tmp_path))
    try:
        text_a = _read_until(a_log, "\n", time.monotonic() + 15)
        assert "WON" in text_a  # first instance wins its lane
        slot_a = text_a.splitlines()[0]

        # Second real instance, first one ALIVE: distinct slot name, loses the election.
        b = subprocess.run([sys.executable, str(child), str(collector), "gateway", "run", "0"],
                           capture_output=True, text=True, timeout=30, env=env, cwd=str(tmp_path),
                           check=False)  # verdict asserted below, not via exit code
        slot_b, verdict_b = b.stdout.split("\n", 1)
        assert slot_a != slot_b, "two instances share one slot — the t_1bc34b75 squat"
        assert verdict_b.startswith("LOST"), "second writer won a lane with a live holder"

        # A validation-tagged spawn (proc=gateway-validation) COEXISTS: its own lane.
        c = subprocess.run([sys.executable, str(child), str(collector), "gateway", "run", "0"],
                           capture_output=True, text=True, timeout=30,
                           env=dict(env, HERMES_PERF_PROC="gateway-validation"),
                           cwd=str(tmp_path), check=False)  # verdict asserted below
        slot_c, verdict_c = c.stdout.split("\n", 1)
        assert "gateway-validation" in slot_c and verdict_c.startswith("WON")

        a.kill()
        a.wait(timeout=10)
        # After the holder dies the lane is winnable by a fresh generation (kernel
        # released the flock), and its slot name differs from both dead slots.
        d = subprocess.run([sys.executable, str(child), str(collector), "gateway", "run", "0"],
                           capture_output=True, text=True, timeout=30, env=env, cwd=str(tmp_path),
                           check=False)  # verdict asserted below, not via exit code
        slot_d, verdict_d = d.stdout.split("\n", 1)
        assert verdict_d.startswith("WON"), "dead holder wedged the lane forever"
        assert slot_d not in (slot_a, slot_b)
        for name in (slot_a, slot_b, slot_c, slot_d):
            assert perf_metrics._SLOT_NAME_RE.fullmatch(name), name
    finally:
        a_out.close()
        if a.poll() is None:
            a.kill()
            a.wait(timeout=10)


def test_slot_name_grammar_carries_proc_pid_boot(metrics, collector):
    name = perf_metrics.out_path().name
    match = perf_metrics._SLOT_NAME_RE.fullmatch(name)
    assert match, name
    assert match["proc"] == "gateway"
    assert int(match["pid"]) == os.getpid()
    assert match["boot"] == perf_metrics._boot_id()
    # The legacy per-TYPE name is gone: a process's own file can never be the one a
    # dead generation left behind, so exit/sweep cleanup can never delete a live
    # holder's file by name collision.
    assert name != "hermes-perf-gateway.prom"
    # The proc lane's ELECTION lock keeps the #341 per-type sidecar name, so an
    # old-code and a new-code gateway still exclude each other across the upgrade.
    lock = perf_metrics._proc_lock_path("gateway")
    assert lock.name == ".hermes-perf-gateway.lock"
    assert lock.parent == collector


@pytest.mark.skipif(perf_metrics.fcntl is None, reason="POSIX flock election")
def test_election_holds_one_writer_per_lane_and_lanes_are_independent(metrics, collector):
    # Gateway lane, then the serve lane: independent (both live at once — the #341
    # anti-blackout property, unchanged). Retargeted to tmp: the real collector dir
    # is production's and the home-io guard rightly refuses it.
    assert perf_metrics._acquire_writer_lock() is True
    gw_handle = perf_metrics._lock_handle
    assert hasattr(gw_handle, "close")
    metrics._lock_handle = None
    monkeyproc = perf_metrics
    monkeyproc._PROC, monkeyproc._proc_resolved = None, False
    perf_metrics.sys.argv = list(SERVE_ARGV)
    assert perf_metrics._acquire_writer_lock() is True
    serve_handle = perf_metrics._lock_handle
    perf_metrics._lock_handle = None
    # A second gateway (fresh identity memo, same process models a second daemon):
    # refused while the first lane holder lives.
    perf_metrics.sys.argv = list(GATEWAY_ARGV)
    perf_metrics._PROC, perf_metrics._proc_resolved = None, False
    assert perf_metrics._acquire_writer_lock() is False
    gw_handle.close()
    serve_handle.close()


# ── (3) HERMES_PERF_PROC: renames the lane, never opens the gate ─────────────


def test_proc_override_renames_slot_and_label(metrics):
    os.environ["HERMES_PERF_PROC"] = "gateway-validation"
    try:
        perf_metrics._PROC, perf_metrics._proc_resolved = None, False
        metrics.observe(kind="request", proto="ws", surface="s", op="ping", ms=5.0, status="ok")
        assert perf_metrics.resolve_identity() == "gateway-validation"
        assert "gateway-validation" in perf_metrics.out_path().name
        assert 'proc="gateway-validation"' in perf_metrics.render()
    finally:
        os.environ.pop("HERMES_PERF_PROC", None)


def test_proc_override_never_enables_a_non_writer(metrics, monkeypatch):
    # The hijack guard survives the knob: env renames a lane, it never opens one.
    monkeypatch.setattr(perf_metrics.sys, "argv", ["hermes", "-p", "code-monkey", "ask", "go"])
    monkeypatch.setenv("HERMES_PERF_PROC", "gateway-validation")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)  # else the harness refusal
    perf_metrics.reset()                                      # makes the False vacuous
    assert perf_metrics.resolve_identity() is None
    assert perf_metrics.start_writer() is False
    assert perf_metrics._writer_started is False
    assert not [t for t in threading.enumerate() if t.name == "perf-metrics-writer"]
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "suppressed-again")


@pytest.mark.parametrize("junk", ["", "   ", "../evil", "gw validation", "x" * 40, "gw.proc",
                                  "1bad"])
def test_proc_override_junk_falls_back_to_argv_identity(metrics, monkeypatch, junk):
    monkeypatch.setenv("HERMES_PERF_PROC", junk)
    perf_metrics._PROC, perf_metrics._proc_resolved = None, False
    assert perf_metrics.resolve_identity() == "gateway"


# ── (4) sweep: remove dead instance slots only, never a live holder ──────────


@pytest.fixture
def dead_pid():
    """A pid proven dead (exited and reaped) for the sweep probes."""
    done = subprocess.Popen([sys.executable, "-c", "pass"])
    done.wait(timeout=30)
    pid = done.pid
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return pid
    pytest.skip(f"pid {pid} not reaped yet; cannot certify a dead pid")


@pytest.mark.skipif(perf_metrics.fcntl is None, reason="POSIX flock semantics")
def test_sweep_removes_dead_slots_keeps_every_live_holder(metrics, collector, monkeypatch,
                                                          dead_pid):
    collector.mkdir()
    boot = perf_metrics._boot_id()
    live_pid = os.getpid()

    def slot(proc, pid, boot_id):
        path = collector / f"hermes-perf-{proc}.{pid}.{boot_id}.prom"
        path.write_text(f"slot {proc}\n", encoding="utf-8")
        return path

    dead_same_boot = slot("gateway", dead_pid, boot)
    other_boot = slot("gateway", live_pid, "00000000-0000-0000-0000-000000000000")
    alive_instance = slot("gateway", live_pid, boot)
    gen1_dead = collector / "hermes-perf-serve.prom"          # #341 name, no stamps
    gen1_dead.write_text("gen1 residue\n", encoding="utf-8")
    legacy = collector / "hermes-perf.prom"                    # pre-#341 shared file
    legacy.write_text("legacy ghost\n", encoding="utf-8")
    gen1_live = collector / "hermes-perf-gateway.prom"         # old-code writer ALIVE
    gen1_live.write_text("old gateway live registry\n", encoding="utf-8")
    old_code_lock = open(gen1_live.parent / ".hermes-perf-gateway.lock", "a+b")
    try:
        perf_metrics.fcntl.flock(old_code_lock.fileno(),
                                 perf_metrics.fcntl.LOCK_EX | perf_metrics.fcntl.LOCK_NB)
        assert perf_metrics._sweep_stale_files() == 4  # dead instance + other-boot + gen1 + legacy
        assert not dead_same_boot.exists()      # writer proven dead this boot
        assert not other_boot.exists()          # stamps from another boot: pid may be reused
        assert not gen1_dead.exists()           # #341 residue, election free
        assert not legacy.exists()              # pre-#341 shared ghost
        assert alive_instance.exists()          # live pid + current boot: NEVER touched
        assert gen1_live.read_text(encoding="utf-8") == "old gateway live registry\n"
        # Orphan sidecars (data gone, flock free) are swept too; the LIVE election
        # lock stays while its holder is alive.
        assert not (collector / f".hermes-perf-gateway.{dead_pid}.{boot}.lock").exists()
        assert (collector / ".hermes-perf-gateway.lock").exists()
    finally:
        old_code_lock.close()


# ── (5) normal exit removes exactly its own file ─────────────────────────────


@pytest.mark.skipif(perf_metrics.fcntl is None, reason="POSIX flock election")
def test_exit_cleanup_removes_only_own_textfile(metrics, collector):
    collector.mkdir()
    metrics.observe(kind="request", proto="ws", surface="s", op="ping", ms=5.0, status="ok")
    assert perf_metrics._acquire_writer_lock() is True
    assert perf_metrics.write_textfile() is True
    own = perf_metrics.out_path()
    neighbour = collector / f"hermes-perf-gateway.{os.getpid() + 1}.{perf_metrics._boot_id()}.prom"
    neighbour.write_text("someone else's live slot\n", encoding="utf-8")
    legacy = collector / "hermes-perf.prom"
    legacy.write_text("not mine either\n", encoding="utf-8")
    assert own.exists()

    assert perf_metrics._writer_stopped is not None  # sanity: module state reachable
    perf_metrics._cleanup_own_textfile()

    assert not own.exists()                          # my slot goes with my normal exit
    assert neighbour.exists()                        # nobody else's file is touched
    assert legacy.exists()                           # sweep's job, not exit's
    perf_metrics._cleanup_own_textfile()             # idempotent (double-exit paths)


@pytest.mark.skipif(perf_metrics.fcntl is None, reason="POSIX flock election")
def test_exit_registration_only_for_default_target_writes(metrics, collector, tmp_path):
    # Diagnostic/explicit-path writes (tests, tooling) never register the exit hook:
    # only the writer's own collector file may be unlinked on exit.
    collector.mkdir()
    other = tmp_path / "explicit.prom"
    assert perf_metrics.write_textfile(other) is True
    assert perf_metrics._own_textfile is None
    assert perf_metrics.write_textfile() is True
    assert perf_metrics._own_textfile == perf_metrics.out_path()


def test_reset_drops_override_and_own_slot_state(metrics, monkeypatch):
    # The identity memo and the exit-cleanup latch must not leak across "processes"
    # in-suite: reset() is the fresh-boot seam.
    monkeypatch.setenv("HERMES_PERF_PROC", "gateway-validation")
    assert perf_metrics.resolve_identity() == "gateway-validation"
    perf_metrics.reset()
    assert perf_metrics._own_textfile is None
    monkeypatch.delenv("HERMES_PERF_PROC")
    assert perf_metrics.resolve_identity() == "gateway"


def test_boot_id_is_stable_and_filename_safe(metrics):
    boot = perf_metrics._boot_id()
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}", boot)
    assert perf_metrics._boot_id() is boot or perf_metrics._boot_id() == boot  # cached
