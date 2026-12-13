"""Regression tests for the per-instance metrics slot contract (t_df4963a6).

Incident (t_1bc34b75): PR #341 gave each PROCESS TYPE its own textfile
``hermes-perf-<proc>.prom``, but the slot name keys on the TYPE, not the instance.
A review/deploy validation ``python -m gateway.run`` booted from a #341 checkout
resolved to the SAME slot as the production gateway; as holders died and restarted
each one rewrote the shared file with ITS OWN registry, and Prometheus served a
histogram that flipped between machines (one series oscillated count
4 -> 45 -> 4 -> 103 between 03:38Z and 13:02Z on 2026-12-12) while every series
carried ``proc="gateway"`` so nobody could tell the writers apart.

The contract under test (per-instance slots, t_30e37ab3):
  * every process INSTANCE gets its own textfile — the name carries the instance
    (pid + boot id), so two ``gateway run`` processes can never share a slot and
    neither can silence the other;
  * ``HERMES_PERF_PROC`` overrides the ``proc`` label: validation spawns boot as
    ``gateway-validation`` and their traffic is separable from production's;
  * a normal exit removes ONLY the exiting process's own file — nothing else in
    the collector directory (clearing other slots is the boot sweep's job);
  * the boot sweep removes slot files whose pid/boot_id are dead and never
    touches a live holder's file.

Every writer here is a REAL subprocess — pid/boot_id liveness must be the
kernel's answer, not a monkeypatched one — pointed at a tmp collector directory.
The live gateway's collector dir and production Prometheus are never touched:
the writers' ``_OUT_DEFAULT`` is repinned to ``tmp_path`` before their first
observation. Each writer observes an op embedding its own pid (``op="pid-<pid>"``),
so a file's owner is provable from CONTENT, not from name guessing.

Expectations against the shared-slot code (origin/main at split time): ALL FIVE are
RED — that is the reproduction the card asks for, one leg each: two live instances
cannot both export; the override knob does not exist; a planned exit removes nothing;
a dead slot and a live slot SHARE ONE NAME so the dead can never be reaped apart from
the live (the incident's flip); the name carries no instance to judge liveness from.
Against the per-instance contract every one passes.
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
# Both colliding writers in the incident booted with the gateway unit's ExecStart
# argv shape (measured live from /proc, t_e6042319) — see _WRITER_SCRIPT.
# Subprocess interpreter boot + import + first 0.05 s writer tick; load only
# stretches it. Every wait below is deadline-bounded on a condition.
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
    for the override test. The pid/boot_id the contract keys on are this child's
    real kernel identity.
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
    """Reap every spawned writer: kill (normal-exit tests exit by themselves)
    then confirm death, so no child outlives the test and none of them ever
    points at the real collector directory."""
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
    # iterdir + endswith, not glob: the per-instance name may be dot-prefixed
    # (``.hermes-perf-<proc>.<pid>.<boot_id>.prom``) and pathlib glob patterns
    # that do not start with a dot must not be relied on to see those. Atomic
    # rewrites publish via os.replace, so a listed ``*.prom`` is always whole.
    return sorted(p for p in collector.iterdir() if p.name.endswith(".prom"))


def _wait_slot_of(collector: Path, pid: int, deadline: float = _DEADLINE_S,
                  ) -> tuple[Path | None, str | None]:
    """The slot file whose CONTENT proves writer ``pid`` exported into it.

    Ownership is content-proven (``op="pid-<pid>"`` is unique per writer process),
    never inferred from the file name — so the same helper works for the
    shared-slot code under test-as-is and the per-instance contract.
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


def test_two_gateway_run_instances_never_share_a_slot(tmp_path, writers):
    # THE flip regression (t_1bc34b75). Two live ``gateway run`` processes MUST
    # each export their own registry, to their own file. RED pre-fix: both
    # identities resolve to hermes-perf-gateway.prom; the second live writer
    # loses the per-file flock and its exchanges NEVER reach Prometheus at all
    # (the blackout half), while holder death/rotation flips the one file's
    # registry between machines (the flip half).
    collector = _collector(tmp_path)
    w1 = _spawn_writer(collector, life_s=300.0)
    writers.append(w1)
    f1, _t1 = _wait_slot_of(collector, w1.pid)
    assert f1 is not None, "first gateway.run writer never produced a textfile"

    w2 = _spawn_writer(collector, life_s=300.0)
    writers.append(w2)
    f2, _t2 = _wait_slot_of(collector, w2.pid)
    assert f2 is not None, (
        "a second live gateway.run instance exported NOTHING — the shared-slot "
        "lockout the per-instance contract forbids (incident: validation process "
        "silenced the production gateway's registry)")
    assert f1 != f2, f"both instances wrote the same slot file: {f1.name}"

    # The instance is readable from the name (card: .hermes-perf-<proc>.<pid>.
    # <boot_id>.prom). RED pre-fix: the name carries only the process TYPE.
    assert str(w1.pid) in f1.name, f1.name
    assert str(w2.pid) in f2.name, f2.name

    # No flip: each file carries its own writer's registry and not the other's.
    assert f'op="pid-{w1.pid}"' in f1.read_text(encoding="utf-8")
    assert f'op="pid-{w2.pid}"' not in f1.read_text(encoding="utf-8")
    assert f'op="pid-{w2.pid}"' in f2.read_text(encoding="utf-8")
    assert {f1, f2} == set(_prom_files(collector))  # exactly two slots, no clobber

    # Scrape safety (the #341 docstring's HARD precondition, now across per-
    # instance files): while both writers are live, the directory must still
    # gather — no metric+label pair may repeat across their files. Shared
    # single-series families (last_write/failures/folds) are what force the
    # slot identity into the label set; pinning it here is what keeps N live
    # instances from poisoning the whole textfile gather.
    overlap = _series_pairs(f1) & _series_pairs(f2)
    assert not overlap, f"pairs repeated across two live slot files: {sorted(overlap)}"


def test_proc_override_yields_gateway_validation(tmp_path, writers):
    # The card's override leg: HERMES_PERF_PROC=gateway-validation must land in
    # BOTH the slot name and the rendered proc label, while a production writer
    # (no override, same argv) keeps proc="gateway" and its own slot. RED
    # pre-fix: the knob does not exist — the validation process resolves to the
    # production gateway's slot and, production being alive, exports nothing (or
    # worse, impersonates prod after a rotation).
    collector = _collector(tmp_path)
    prod = _spawn_writer(collector, life_s=300.0)
    writers.append(prod)
    f_prod, _ = _wait_slot_of(collector, prod.pid)
    assert f_prod is not None, "production gateway writer never produced a textfile"

    val = _spawn_writer(collector, life_s=300.0, proc="gateway-validation")
    writers.append(val)
    f_val, t_val = _wait_slot_of(collector, val.pid)
    assert f_val is not None, (
        "the gateway-validation writer exported nothing — pre-fix it resolves "
        "to the production gateway's slot and loses it")
    assert f_val != f_prod
    assert "gateway-validation" in f_val.name, f_val.name
    assert 'proc="gateway-validation"' in t_val
    assert 'proc="gateway"' not in t_val  # validation traffic is never prod-labelled
    # Production's slot is untouched by the validation boot: its file still
    # carries its own registry and the production label.
    t_prod_now = f_prod.read_text(encoding="utf-8")
    assert f'op="pid-{prod.pid}"' in t_prod_now and 'proc="gateway"' in t_prod_now
    # And the pair-uniqueness precondition holds across production + validation.
    overlap = _series_pairs(f_val) & _series_pairs(f_prod)
    assert not overlap, f"pairs repeated across live slot files: {sorted(overlap)}"


def test_normal_exit_removes_only_own_file(tmp_path, writers):
    # Exit leg of the contract: a PLANNED exit (not a kill) removes exactly one
    # file — the exiter's own slot. It must not touch a live holder's file, and
    # must not clear a dead ghost either (that is the boot sweep's job, not the
    # exit path's). RED pre-fix: normal exit removes nothing — the slot waits
    # for some future boot sweep, so the directory serves a stale registry as
    # if live until then.
    collector = _collector(tmp_path)
    live = _spawn_writer(collector, life_s=300.0)
    writers.append(live)
    f_live, _ = _wait_slot_of(collector, live.pid)
    assert f_live is not None

    exiting = _spawn_writer(collector, life_s=0.5)  # exits by itself, cleanly
    writers.append(exiting)
    f_exit, _ = _wait_slot_of(collector, exiting.pid)
    assert f_exit is not None, "exiting writer never produced its slot file"
    # The exiter's boot sweep has already run (its file exists); plant a dead
    # ghost AFTER it so no sweep can be blamed for what happens at exit.
    ghost = collector / "hermes-perf-ghost.prom"
    ghost.write_text("ghost registry\n", encoding="utf-8")

    assert exiting.wait(timeout=_DEADLINE_S) == 0  # planned exit, not killed
    assert _wait_gone(f_exit), (
        "normal exit left the writer's own slot file behind — the directory keeps "
        "exporting a dead registry until some later boot sweep")
    assert f_live.exists(), "exit cleanup deleted a live holder's slot"
    assert f'op="pid-{live.pid}"' in f_live.read_text(encoding="utf-8")
    assert ghost.read_text(encoding="utf-8") == "ghost registry\n", (
        "exit cleanup removed a file that was not its own")


def test_boot_sweep_removes_dead_slots_and_skips_live_holders(tmp_path, writers):
    # Sweep leg with REAL process liveness: a SIGKILLed writer's slot (no exit
    # cleanup ran) is residue — a later boot must take it while never touching a
    # live holder's file. RED pre-fix for the incident's own reason: the dead
    # writer and the live one SHARE one slot name, so the dead slot is not
    # reaped apart from the live one at all (registry flip on every rotation).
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
    assert f_live.exists(), "the booting live instance's own slot vanished"

    sweeper = _spawn_writer(collector, life_s=300.0)
    writers.append(sweeper)
    f_sweep, _ = _wait_slot_of(collector, sweeper.pid)
    assert f_sweep is not None, "booting sweeper writer never exported"
    assert not f_dead.exists()
    assert f_live.exists(), "boot sweep deleted a live holder's slot"
    assert f'op="pid-{live.pid}"' in f_live.read_text(encoding="utf-8")
    assert live.poll() is None and sweeper.poll() is None  # distinct instances, both live


def test_sweep_judges_liveness_from_the_slot_name(tmp_path, writers):
    # The sweep must read INSTANCE liveness, not just lock state: a slot file
    # that names a DEAD pid (copied from a live slot, so its boot_id is current
    # and its flock is free) is residue and goes; the live pid's own file stays.
    # RED pre-fix: the slot name carries no pid at all, so this identity is not
    # even readable. The dead pid is a freshly reaped child — the standard
    # certainly-dead pid; reuse inside this window is not a practical risk.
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
    f_fake.write_text(t_live, encoding="utf-8")  # same boot_id, DEAD pid in the name

    sweeper = _spawn_writer(collector, life_s=300.0)
    writers.append(sweeper)
    f_sweep, _ = _wait_slot_of(collector, sweeper.pid)
    assert f_sweep is not None, "booting sweeper writer never exported"
    assert _wait_gone(f_fake), (
        f"boot sweep kept slot {f_fake.name} naming dead pid — liveness is not "
        "being judged from the instance in the name")
    assert f_live.exists(), "boot sweep deleted the live holder's own slot"
    assert f'op="pid-{live.pid}"' in f_live.read_text(encoding="utf-8")


def _dead_pid() -> int:
    """A pid the kernel has certainly reaped (short-lived child, waited)."""
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait(timeout=10)
    return gone.pid
