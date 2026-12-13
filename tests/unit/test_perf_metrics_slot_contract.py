"""Process-level regression tests for the per-instance metrics slot contract
(t_df4963a6; implementation t_30e37ab3, incident t_1bc34b75).

The 2026-12-12 collision: #341 keyed the textfile on the PROCESS TYPE
(``hermes-perf-gateway.prom``), so a review/deploy validation ``gateway run``
process and the production gateway shared ONE slot — the exported histogram
flipped between their registries (one series oscillated count 4 -> 45 -> 4 ->
103 over ~9 h) and every series was labelled proc="gateway", so nobody could
tell the writers apart.

These are the BLACK-BOX counterpart to tests/unit/test_perf_metrics_slots.py:
every writer here is a REAL subprocess booted with the gateway unit's ExecStart
argv (liveness and elections must be the kernel's answer, not a monkeypatched
one), and file ownership is proven from CONTENT — each writer observes an op
embedding its pid (``op="pid-<pid>"``) so which registry landed in which file
is verifiable, which is exactly what the incident's flip destroyed. The
contract under test (t_30e37ab3):

  * slots are per INSTANCE — ``hermes-perf-<proc>.<pid>.<boot>.prom``; two
    processes are physically unable to share a file;
  * one live writer per lane (``proc`` value) wins the lane election flock;
    the loser exports nothing while a live holder owns the lane; after the
    holder DIES the lane is winnable — no permanent blackout;
  * ``HERMES_PERF_PROC`` renames the lane, never opens one: a validation
    spawn reports ``gateway-validation`` in both its slot name and its
    ``proc`` label, and coexists with production's ``gateway`` lane;
  * a normal exit removes ONLY the exiter's own slot;
  * the boot sweep removes stamped slots whose pid/boot_id prove the writer
    dead and never touches a live holder's file.

Every writer is pointed at a tmp_path collector directory — the live gateway's
collector dir and production Prometheus are never touched.

Pre-fix expectations (origin/main at split): all process-level legs are RED —
the slot name carries no pid (identity unreadable), the knob does not exist,
exit removes nothing, and a dead generation's slot and the live one share one
name so the dead can never be reaped apart from the live (the flip).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

import perf_metrics

pytestmark = pytest.mark.skipif(
    perf_metrics.fcntl is None,
    reason="POSIX flock/pid liveness semantics (matches the t_e6042319 sweep tests)")

_ROOT = str(Path(perf_metrics.__file__).resolve().parent)
# Subprocess interpreter boot + import + first writer tick; load only stretches
# it. Every wait below is deadline-bounded on a condition.
_DEADLINE_S = 20.0

_WRITER_SCRIPT = """
import os, sys, time
sys.path.insert(0, os.environ["PERF_TEST_ROOT"])
sys.argv = ["hermes", "gateway", "run"]  # identity IS the argv subcommand (t_e6042319)
import perf_metrics
perf_metrics._OUT_DEFAULT = os.path.join(os.environ["PERF_TEST_COLLECTOR"],
                                         "hermes-perf.prom")
perf_metrics._INTERVAL_S = 0.05  # test cadence; production band stays 15-30 s
perf_metrics.observe(kind="request", proto="ws", surface="slot_contract",
                     op="pid-" + str(os.getpid()), ms=1.0, status="ok")
assert perf_metrics.start_writer() is True, "start_writer refused a gateway.run identity"
time.sleep(float(os.environ["PERF_TEST_LIFE"]))  # live until killed (or LIFE runs out)
"""


def _spawn_writer(collector: Path, life_s: float, proc: str | None = None,
                  ) -> subprocess.Popen:
    """Boot one gateway.run writer instance against a tmp collector directory.

    The env is scrubbed the way ``dispatch_baseline_env`` scrubs it (no
    ``PYTEST_CURRENT_TEST`` marker — the harness suppresses the writer thread —
    and no ambient Hermes/systemd context); ``HERMES_PERF_PROC`` is then set only
    for the validation-lane tests. The pid/boot the contract keys on are this
    child's real kernel identity.
    """
    env = {k: v for k, v in os.environ.items()
           if k != "PYTEST_CURRENT_TEST"
           and not k.startswith("HERMES_")
           and k not in {"_HERMES_GATEWAY", "INVOCATION_ID", "SYSTEMD_EXEC_PID",
                         "PYTHONPATH"}}
    env.update({"PERF_TEST_ROOT": _ROOT,
                "PERF_TEST_COLLECTOR": str(collector),
                "PERF_TEST_LIFE": str(life_s)})
    if proc is not None:
        env["HERMES_PERF_PROC"] = proc
    return subprocess.Popen([sys.executable, "-c", _WRITER_SCRIPT], env=env,
                            stdout=subprocess.DEVNULL)


@pytest.fixture
def writers():
    """Reap every spawned writer (normal-exit tests exit by themselves) so no
    child outlives the test and none ever points at the real collector dir."""
    procs: list[subprocess.Popen] = []
    yield procs
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def _collector(tmp_path: Path) -> Path:
    collector = tmp_path / "collector"
    collector.mkdir()
    return collector


def _prom_files(collector: Path) -> list[Path]:
    # iterdir + endswith, not glob: keeps working whatever prefix the slot name
    # carries. Atomic rewrites publish via os.replace, so a listed ``*.prom``
    # is always whole (tmp names end ``.tmp`` and are skipped here).
    return sorted(p for p in collector.iterdir() if p.name.endswith(".prom"))


def _wait_slot_of(collector: Path, pid: int, deadline: float = _DEADLINE_S,
                  ) -> tuple[Path | None, str | None]:
    """The slot file whose CONTENT proves writer ``pid`` exported into it.

    Ownership is content-proven (``op="pid-<pid>"`` is unique per writer
    process), never inferred from the name — so the same helper observes both
    the shared-slot code under test-as-is and the per-instance contract.
    """
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        for path in _prom_files(collector):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue  # replaced between listing and reading; next round re-lists
            if f'op="pid-{pid}"' in text:
                return path, text
        time.sleep(0.1)
    return None, None


def _wait_gone(path: Path, deadline: float = _DEADLINE_S) -> bool:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if not path.exists():
            return True
        time.sleep(0.1)
    return False


def _series_pairs(path: Path) -> set[str]:
    """Series identity as client_golang sees it: metric name + full label set."""
    return {line.split(" ", 1)[0]
            for line in path.read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")}


def _pairs_unique_across(files: list[Path]) -> tuple[bool, list[str]]:
    """The one-gather precondition over the WHOLE directory: no metric+label
    pair may appear in two files, live OR dead — node_exporter reads every
    ``*.prom``, it does not know which writer died."""
    seen: dict[str, str] = {}
    dupes: list[str] = []
    for path in files:
        for pair in _series_pairs(path):
            if pair in seen:
                dupes.append(f"{pair} in {seen[pair]} AND {path.name}")
            else:
                seen[pair] = path.name
    return (not dupes), dupes


def _boot_holder_and_loser(collector: Path, writers):
    """Holder W1 exporting, loser W2 booted against the SAME lane, both alive."""
    w1 = _spawn_writer(collector, life_s=300.0)
    writers.append(w1)
    f1, _ = _wait_slot_of(collector, w1.pid)
    assert f1 is not None, "first gateway.run writer never produced a textfile"
    w2 = _spawn_writer(collector, life_s=300.0)
    writers.append(w2)
    time.sleep(1.0)  # health: allow HX013 -- LOSING is unobservable positively: the
    # loser exports nothing ever, so "gave it several election ticks" is a fixed
    # settle, not a missing-condition wait (precedent: SSE distributed sleeps)
    return w1, f1, w2


def test_two_gateway_run_processes_do_not_share_a_slot(tmp_path, writers):
    # THE collision, content-level. (a) The slot name carries the INSTANCE pid —
    # identity is readable (RED pre-fix: the name is the process TYPE only).
    # (b) While holder and loser are both alive the directory holds exactly ONE
    # gateway-lane file, and the loser's registry is nowhere: no sharing, no
    # silent clobber, no flip — the loser can neither corrupt nor replace the
    # holder's exported registry while it lives.
    # (c) After the holder DIES the loser's lane becomes winnable: it eventually
    # exports to a slot NAMED WITH ITS OWN PID, different from the dead slot
    # (RED pre-fix: it would take over the dead process's name — the same
    # identity two processes just shared).
    collector = _collector(tmp_path)
    w1, f1, w2 = _boot_holder_and_loser(collector, writers)
    assert str(w1.pid) in f1.name, f"slot name carries no instance pid: {f1.name}"

    lane_files = _prom_files(collector)
    assert [p.name for p in lane_files] == [f1.name], (
        f"two gateway.run processes produced {len(lane_files)} files: a shared or "
        f"squatted slot is exactly what the per-instance contract forbids")
    assert f'op="pid-{w1.pid}"' in f1.read_text(encoding="utf-8")
    assert all(f'op="pid-{w2.pid}"' not in p.read_text(encoding="utf-8")
               for p in _prom_files(collector)), (
        "the losing writer wrote its registry somewhere — the lane election must "
        "exclude it entirely while a live holder owns the lane")

    w1.kill()
    w1.wait(timeout=10)  # kernel-released election lock
    f2, _ = _wait_slot_of(collector, w2.pid)
    assert f2 is not None, (
        "after the holder died the loser never took over — permanent blackout of "
        "the whole lane (the t_e6042319 trade was unexported-while-held, not dead-forever)")
    assert f2 != f1
    assert str(w2.pid) in f2.name, f"takeover slot carries no instance pid: {f2.name}"
    assert f'op="pid-{w2.pid}"' in f2.read_text(encoding="utf-8")


@pytest.mark.xfail(
    strict=True,
    reason="FINDING (t_df4963a6 -> t_30e37ab3 review): an ALREADY-RUNNING loser wins "
           "the lane after the holder crashes WITHOUT a boot sweep (the sweep runs "
           "once, at its own boot, when the holder was still alive). The dead "
           "holder's stamped slot then coexists with the winner's fresh slot in the "
           "directory node_exporter reads — same proc lane, identical singleton "
           "series (last_write/folds/failures) -> duplicate pairs -> client_golang "
           "fails the WHOLE textfile gather, which is strictly worse than the flip. "
           "Fix shape: re-run the sweep on winning the election, or refuse takeover "
           "by long-lived losers. Review lane decides severity; unxfail when fixed.")
def test_takeover_by_a_running_loser_keeps_the_directory_gatherable(tmp_path, writers):
    # The one-gather precondition covers DEAD files too: node_exporter globs
    # every *.prom regardless of which writer died. After a crash-takeover the
    # directory must still carry no duplicated metric+label pair.
    collector = _collector(tmp_path)
    w1, _f1, w2 = _boot_holder_and_loser(collector, writers)
    w1.kill()
    w1.wait(timeout=10)
    f2, _ = _wait_slot_of(collector, w2.pid)
    assert f2 is not None
    unique, dupes = _pairs_unique_across(_prom_files(collector))
    assert unique, f"pairs repeat across files after takeover: {dupes}"


def test_proc_override_yields_gateway_validation(tmp_path, writers):
    # The card's override leg: HERMES_PERF_PROC=gateway-validation must land in
    # BOTH the slot name and the rendered proc label, while a production writer
    # (no override, same argv) keeps proc="gateway" and its own lane — the two
    # COEXIST (separate elections), which is the whole point: validation traffic
    # becomes separable instead of impersonating or queueing behind production.
    # RED pre-fix: the knob does not exist — the validation process resolves to
    # the production gateway's lane and, production being alive, exports nothing.
    collector = _collector(tmp_path)
    prod = _spawn_writer(collector, life_s=300.0)
    writers.append(prod)
    f_prod, _ = _wait_slot_of(collector, prod.pid)
    assert f_prod is not None, "production gateway writer never produced a textfile"

    val = _spawn_writer(collector, life_s=300.0, proc="gateway-validation")
    writers.append(val)
    f_val, t_val = _wait_slot_of(collector, val.pid)
    assert f_val is not None, (
        "the gateway-validation writer exported nothing — pre-fix it resolves to "
        "the production gateway's lane and loses the election to it")
    assert f_val != f_prod
    assert "gateway-validation" in f_val.name, f_val.name
    assert 'proc="gateway-validation"' in t_val
    assert 'proc="gateway"' not in t_val  # validation traffic is never prod-labelled
    t_prod_now = f_prod.read_text(encoding="utf-8")
    assert f'op="pid-{prod.pid}"' in t_prod_now and 'proc="gateway"' in t_prod_now
    unique, dupes = _pairs_unique_across(_prom_files(collector))
    assert unique, f"pairs repeat across the two live lanes: {dupes}"


def test_normal_exit_removes_only_own_file(tmp_path, writers):
    # Exit leg: a PLANNED exit (not a kill) removes exactly one file — the
    # exiter's own slot. Not the live holder's; not a dead ghost either (clearing
    # others is the boot sweep's job, not the exit path's). RED pre-fix: normal
    # exit removes nothing AND (env ignored) the exiter could not even open a
    # slot while the live holder owns the gateway lane — hence it boots on its
    # own validation lane so the pre-fix failure lands on the EXIT leg, not the
    # election leg.
    collector = _collector(tmp_path)
    live = _spawn_writer(collector, life_s=300.0)
    writers.append(live)
    f_live, _ = _wait_slot_of(collector, live.pid)
    assert f_live is not None

    exiting = _spawn_writer(collector, life_s=0.5, proc="gateway-validation")
    writers.append(exiting)
    f_exit, _ = _wait_slot_of(collector, exiting.pid)
    assert f_exit is not None, "exiting writer never produced its slot file"
    # The exiter's boot sweep has already run (its file exists); plant a dead
    # ghost AFTER it so no sweep can be blamed for what happens at exit.
    ghost = collector / "hermes-perf-ghost.prom"
    ghost.write_text("ghost registry\n", encoding="utf-8")

    assert exiting.wait(timeout=_DEADLINE_S) == 0  # planned exit, not killed
    assert _wait_gone(f_exit), (
        "normal exit left the writer's own slot behind — the directory keeps "
        "exporting a dead registry until some later boot sweep")
    assert f_live.exists(), "exit cleanup deleted a live holder's slot"
    assert f'op="pid-{live.pid}"' in f_live.read_text(encoding="utf-8")
    assert ghost.read_text(encoding="utf-8") == "ghost registry\n", (
        "exit cleanup removed a file that was not its own")


def test_boot_sweep_removes_dead_slots_and_skips_live_holders(tmp_path, writers):
    # Sweep leg with REAL process liveness. A SIGKILLed writer's slot (no exit
    # cleanup ran) is residue: the NEXT boot's sweep must take it while never
    # touching the live holder's stamped slot. A loser's boot sweeps too — it
    # cannot export (holder alive) yet its sweep must still run, proven by a
    # planted un-stamped ghost that only a boot sweep removes. RED pre-fix: the
    # dead writer's slot and the live one SHARE ONE NAME, so the dead slot can
    # never be reaped apart from the live one (the incident's flip, in one file).
    collector = _collector(tmp_path)
    dead = _spawn_writer(collector, life_s=300.0)
    writers.append(dead)
    f_dead, _ = _wait_slot_of(collector, dead.pid)
    assert f_dead is not None
    dead.kill()
    dead.wait(timeout=10)  # reaped: the kernel now says this pid is dead
    assert f_dead.exists(), "crash residue vanished before any boot ran (what removed it?)"

    live = _spawn_writer(collector, life_s=300.0)
    writers.append(live)
    f_live, _ = _wait_slot_of(collector, live.pid)
    assert f_live is not None
    assert f_live != f_dead, (
        "dead and live writers share ONE slot name — the dead slot can never be "
        "reaped without clobbering the live one (the incident's flip)")
    assert _wait_gone(f_dead), "a dead writer's slot survived the next instance's boot"

    # A LOSER boots: it never exports (live holder owns the lane) but its sweep
    # must run anyway. The ghost only matches a sweep — nothing else deletes it.
    ghost = collector / "hermes-perf-ghost.prom"
    ghost.write_text("dead generation\n", encoding="utf-8")
    loser = _spawn_writer(collector, life_s=300.0)
    writers.append(loser)
    assert _wait_gone(ghost), "a booting loser ran no sweep — its ghost survives"
    assert f_live.exists(), "the loser's boot sweep deleted the live holder's slot"
    assert f'op="pid-{live.pid}"' in f_live.read_text(encoding="utf-8")
    assert live.poll() is None and loser.poll() is None  # both still alive, distinct


def test_sweep_judges_liveness_from_the_slot_name(tmp_path, writers):
    # The sweep must read INSTANCE liveness from the name: a stamped slot naming
    # a DEAD pid (copied from the live slot, so its boot stamp is CURRENT and its
    # own sidecar flock is free) is residue and goes; the live pid's slot stays.
    # RED pre-fix: the slot name carries no pid at all — the identity this leg
    # judges does not exist to be read. The dead pid is a freshly reaped child:
    # the standard certainly-dead pid, reuse inside this window is not practical.
    collector = _collector(tmp_path)
    live = _spawn_writer(collector, life_s=300.0)
    writers.append(live)
    f_live, t_live = _wait_slot_of(collector, live.pid)
    assert f_live is not None and t_live is not None
    assert str(live.pid) in f_live.name, (
        f"slot name does not carry the writer's pid: {f_live.name}")

    dead_pid = _dead_pid()  # child exited AND reaped: the kernel says it is dead
    pid_token = r"(?<!\d)" + str(live.pid) + r"(?!\d)"  # the whole digit run only
    fake_name = re.sub(pid_token, str(dead_pid), f_live.name, count=1)
    assert fake_name != f_live.name
    f_fake = collector / fake_name
    f_fake.write_text(t_live, encoding="utf-8")  # current boot, DEAD pid in the name

    booter = _spawn_writer(collector, life_s=300.0)  # its sweep runs (loser or not)
    writers.append(booter)
    assert _wait_gone(f_fake), (
        f"boot sweep kept slot {f_fake.name} naming dead pid {dead_pid} — liveness "
        "is not being judged from the instance stamps in the name")
    assert f_live.exists(), "boot sweep deleted the live holder's own slot"
    assert f'op="pid-{live.pid}"' in f_live.read_text(encoding="utf-8")


def _dead_pid() -> int:
    """A pid the kernel has certainly reaped (short-lived child, waited)."""
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait(timeout=10)
    return gone.pid
