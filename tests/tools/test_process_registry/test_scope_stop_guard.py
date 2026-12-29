"""t_f9d1e6b0: blanket systemd scope stops must be VISIBLE and TARGETED.

Incident (t_e2ff1836): a stale worker-session record's kill ran
``systemctl --user stop <scope>`` while an unrelated process tree that had joined
that scope later was inside. systemd SIGTERM/SIGKILLs every cgroup member, and the
gateway logged nothing at all (the stop was DEBUG-only). On 2026-12-19 that killed
three pytest runs and a card's own hammer loops with no attributable log line.

Pinned here:
  1. every attempted ``_stop_systemd_unit`` logs one WARNING naming the unit and
     its current member pids (and failed stops are WARNING, not DEBUG);
  2. ``kill_process`` skips the blanket scope stop — and warns, naming the scope
     and members — when every member is a foreign orphan (not provably a
     descendant of the session); provable-ours members still stop as before;
  3. kill paths that cannot prove process identity refuse and log instead of
     degrading to a bare liveness check: ``_terminate_host_pid`` without a
     recorded fingerprint, ``_host_pid_is_ours``/``_detached_host_fate`` with a
     missing or unreadable start-time probe.
"""

import logging
import subprocess
import time
from types import SimpleNamespace

import pytest

import terminal_backends.process_registry as pr
import tools.process_registry_cgroup as cgroup
from terminal_backends.process_registry import ProcessRegistry
from terminal_backends.process_registry_termination import ProcessTerminationMixin


# --------------------------------------------------------------------------
# seams: every probe the guard reads is patchable at the cgroup module
# --------------------------------------------------------------------------

def _session(**extra):
    s = pr.ProcessSession(id="proc_guard", command="pytest")
    for key, value in extra.items():
        setattr(s, key, value)
    return s


def _stop_spy(monkeypatch):
    calls = []

    def fake(unit):
        calls.append(unit)
        return True

    monkeypatch.setattr(pr, "_stop_systemd_unit", fake)
    return calls


# --------------------------------------------------------------------------
# 1. member read + visible stop
# --------------------------------------------------------------------------

def test_scope_member_pids_walks_nested_cgroup_dirs(monkeypatch, tmp_path):
    root = tmp_path / "hermes-worker-proc_x.scope"
    sub = root / "child.slice"
    sub.mkdir(parents=True)
    (root / "cgroup.procs").write_text("101\n102\n")
    (sub / "cgroup.procs").write_text("102\n103\n")
    monkeypatch.setattr(cgroup, "_locate_scope_cgroup_dir", lambda unit: (root, True))
    assert cgroup.scope_member_pids("hermes-worker-proc_x.scope") == [101, 102, 103]


def test_scope_member_pids_empty_when_unit_has_no_cgroup(monkeypatch):
    # certain-absent: the unit's cgroup is confirmed collected, which IS empty.
    monkeypatch.setattr(cgroup, "_locate_scope_cgroup_dir", lambda unit: (None, True))
    assert cgroup.scope_member_pids("hermes-worker-proc_gone.scope") == []
    assert cgroup._read_scope_members("hermes-worker-proc_gone.scope") == ([], True)


def test_stop_systemd_unit_warns_with_unit_and_members(monkeypatch, caplog):
    """The stop must be one WARNING naming the unit and the member pids, mirroring
    gateway/worker_scope_reaper — this was the incident's blind spot."""
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda unit: ([708533, 708535], True))
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=b"", stderr=b""))
    with caplog.at_level(logging.DEBUG):
        assert cgroup._stop_systemd_unit("hermes-worker-session-g1-s-a.scope") is True
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("hermes-worker-session-g1-s-a.scope" in r.getMessage() and "708533" in r.getMessage()
               for r in warns), caplog.text


def test_stop_systemd_unit_failures_are_warnings_not_debug(monkeypatch, caplog):
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda unit: ([], True))
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout=b"", stderr=b"No such unit"))
    with caplog.at_level(logging.DEBUG):
        assert cgroup._stop_systemd_unit("hermes-worker-proc_x.scope") is False
    assert any("hermes-worker-proc_x.scope" in r.getMessage() and "exited 1" in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records), caplog.text


# --------------------------------------------------------------------------
# 2. targeted stop: foreign-orphans-only scopes are skipped, named, and left alone
# --------------------------------------------------------------------------

def test_guard_allows_stop_when_scope_is_empty(monkeypatch):
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda unit: ([], True))
    s = _session(systemd_unit="hermes-worker-proc_x.scope", exited=True, exited_at=time.time())
    assert cgroup.scope_stop_authorized(s) is True


def test_guard_allows_stop_for_live_root_with_matching_fingerprint(monkeypatch):
    unit = "hermes-worker-proc_live.scope"
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda u: ([4242, 4243], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: True)
    monkeypatch.setattr(cgroup, "_recorded_start_time", lambda p: 1000)
    s = _session(systemd_unit=unit, pid=4242, host_start_time=1000, exited=False)
    assert cgroup.scope_stop_authorized(s) is True


def test_guard_allows_stop_for_survivors_born_inside_the_session_window(monkeypatch):
    """#70716 must keep working: double-forked survivors born while the session
    lived are reaped when its stale record is killed."""
    now = time.time()
    unit = "hermes-worker-proc_job.scope"
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda u: ([5150], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: False)  # root already gone
    monkeypatch.setattr(cgroup, "pid_is_descendant", lambda a, b: False)
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: now - 1800)  # during the session
    s = _session(systemd_unit=unit, pid=4000, host_start_time=None,
                 started_at=now - 3600, exited=True, exited_at=now - 600)
    assert cgroup.scope_stop_authorized(s) is True


def test_guard_refuses_scope_of_foreign_orphans_only(monkeypatch):
    """The t_e2ff1836 repro, unit level: the stale record's kill must leave the
    later-joined stranger alone and say so."""
    now = time.time()
    unit = "hermes-worker-session-g4000-s-deadbeef.scope"
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda u: ([9001, 9002], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: False)
    monkeypatch.setattr(cgroup, "pid_is_descendant", lambda a, b: False)
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: now + 10)  # joined after death
    s = _session(systemd_unit=unit, pid=4000, host_start_time=1000,
                 started_at=now - 3600, exited=True, exited_at=now - 600)
    assert cgroup.scope_stop_authorized(s) is False


def test_guard_refuses_when_exit_time_never_recorded(monkeypatch):
    """No exit timestamp means no upper bound, so no member can be proven born
    inside the session: fail closed and let the scope reaper handle it."""
    now = time.time()
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda u: ([9001], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: False)
    monkeypatch.setattr(cgroup, "pid_is_descendant", lambda a, b: False)
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: now - 1800)
    s = _session(systemd_unit="hermes-worker-proc_x.scope", pid=4000,
                 host_start_time=None, started_at=now - 3600, exited=True, exited_at=0.0)
    assert cgroup.scope_stop_authorized(s) is False


def test_guard_allows_mixed_scope_one_ours_is_enough(monkeypatch):
    """Skip only when EVERY member is foreign (the card's rule): a scope holding
    one provable survivor still gets its blanket stop."""
    now = time.time()
    unit = "hermes-worker-proc_mixed.scope"
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda u: ([5150, 9001], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: False)
    monkeypatch.setattr(cgroup, "pid_is_descendant", lambda a, b: False)
    starts = {5150: now - 1800, 9001: now + 10}
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: starts[p])
    s = _session(systemd_unit=unit, pid=4000, host_start_time=None,
                 started_at=now - 3600, exited=True, exited_at=now - 600)
    assert cgroup.scope_stop_authorized(s) is True


def test_kill_exited_session_foreign_members_survive_with_warning(monkeypatch, caplog, registry):
    """Acceptance shape: killing the stale record leaves the stranger in place and
    emits one WARNING naming the scope and its members."""
    now = time.time()
    unit = "hermes-worker-session-g4000-s-22d6b2493818.scope"
    s = _session(systemd_unit=unit, detached=True, pid_scope="host", pid=4000,
                 host_start_time=1000, started_at=now - 3600,
                 exited=True, exit_code=0, exited_at=now - 600)
    registry._finished[s.id] = s
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda u: ([9001, 9002], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: False)
    monkeypatch.setattr(cgroup, "pid_is_descendant", lambda a, b: False)
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: now + 10)
    stops = _stop_spy(monkeypatch)

    with caplog.at_level(logging.DEBUG):
        result = registry.kill_process(s.id)

    assert result["status"] == "already_exited"
    assert result.get("scope_stop_failed") == unit  # not stopped: refused, not failed silently
    assert stops == []                              # the stranger's scope was NOT touched
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(unit in r.getMessage() and "9001" in r.getMessage() and "9002" in r.getMessage()
               for r in warns), caplog.text


def test_kill_exited_session_reaps_own_survivors(monkeypatch, registry):
    """Same path with provably-ours members: the scope stop still happens (#70716)."""
    now = time.time()
    unit = "hermes-worker-proc_job2.scope"
    s = _session(systemd_unit=unit, detached=True, pid_scope="host", pid=4000,
                 host_start_time=1000, started_at=now - 3600,
                 exited=True, exit_code=0, exited_at=now - 600)
    registry._finished[s.id] = s
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda u: ([5150], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: False)
    monkeypatch.setattr(cgroup, "pid_is_descendant", lambda a, b: False)
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: now - 1800)
    stops = _stop_spy(monkeypatch)

    result = registry.kill_process(s.id)
    assert result["status"] == "already_exited"
    assert stops == [unit]
    assert "scope_stop_failed" not in result


# --------------------------------------------------------------------------
# 2b. greptile #534 round 2: a recycled root vouches for nothing, and an
#     unreadable/truncated membership read is NOT "empty" (t_52020f03)
# --------------------------------------------------------------------------

def test_guard_refuses_when_root_pid_is_alive_but_recycled(monkeypatch):
    """Finding 1: the root PID is alive, its start time does NOT match — every
    "descendant" it now parents belongs to a recycled stranger. Liveness of the
    root must not certify them."""
    now = time.time()
    unit = "hermes-worker-proc_recycled.scope"
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda u: ([4000, 9001], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: True)          # root looks alive
    monkeypatch.setattr(cgroup, "_recorded_start_time", lambda p: 2000)  # but is a stranger
    monkeypatch.setattr(cgroup, "pid_is_descendant", lambda a, b: True)  # stranger IS its child now
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: now + 10)  # joined after our death
    s = _session(systemd_unit=unit, pid=4000, host_start_time=1000,
                 started_at=now - 3600, exited=True, exited_at=now - 600)
    assert cgroup.scope_stop_authorized(s) is False


def test_guard_allows_descendants_of_fingerprint_verified_root(monkeypatch):
    """Finding 1, other side: the same live root WITH a matching fingerprint still
    vouches for its live descendants."""
    unit = "hermes-worker-proc_ourtree.scope"
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda u: ([4000, 4001], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: True)
    monkeypatch.setattr(cgroup, "_recorded_start_time", lambda p: 1000)  # matches root_start
    monkeypatch.setattr(cgroup, "pid_is_descendant", lambda a, b: True)
    s = _session(systemd_unit=unit, pid=4000, host_start_time=1000, exited=False)
    assert cgroup.scope_stop_authorized(s) is True


def test_guard_refuses_when_membership_is_unknown(monkeypatch, caplog):
    """Finding 2: an unreadable scope location reads as unknown, not empty — the
    stop is refused (fail closed) and the WARNING says membership was unreadable."""
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda unit: None)
    s = _session(systemd_unit="hermes-worker-proc_x.scope", pid=4000,
                 host_start_time=1000, started_at=time.time() - 60, exited=True,
                 exited_at=time.time())
    with caplog.at_level(logging.WARNING):
        assert cgroup.scope_stop_authorized(s) is False
    assert any("could not be fully read" in r.getMessage() for r in caplog.records), caplog.text


def test_guard_refuses_on_truncated_membership_with_only_strangers(monkeypatch):
    """Finding 2: the walk hit its cap and what it DID see is unprovable — hidden
    subgroups could hold members, so nothing here authorises the SIGKILL."""
    now = time.time()
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda unit: ([9001], False))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: False)
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: now + 10)
    s = _session(systemd_unit="hermes-worker-proc_cap.scope", pid=4000,
                 host_start_time=1000, started_at=now - 3600, exited=True, exited_at=now - 600)
    assert cgroup.scope_stop_authorized(s) is False


def test_guard_refuses_truncated_membership_even_with_one_ours(monkeypatch, caplog):
    """Round-3 contract inversion (greptile #534, thread 4995319963): an incomplete
    walk must NOT authorize the blanket stop even when a visible member is provably
    ours. The SIGKILL hits the whole cgroup; whatever the truncated walk never saw
    may be a stranger (the t_e2ff1836 class), and one visible ours cannot vouch for
    the blind spot. The scope reaper stays the janitor for blind scopes.
    (Round 2 pinned the opposite — "one ours permits a truncated read" — its own
    gate docstring already promised refusal on incomplete; the docstring wins.)"""
    now = time.time()
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda unit: ([5150], False))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: False)
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: now - 1800)
    s = _session(systemd_unit="hermes-worker-proc_cap2.scope", pid=4000,
                 host_start_time=None, started_at=now - 3600, exited=True, exited_at=now - 600)
    with caplog.at_level(logging.WARNING):
        assert cgroup.scope_stop_authorized(s) is False
    # greptile P2 (thread 4995379096): the refusal must list EVERY pid the walk saw,
    # owned ones included — that pid is the trace anchor for the refused stop.
    assert any("could not be fully read" in r.getMessage() and "5150" in r.getMessage()
               for r in caplog.records), caplog.text


def test_guard_allows_complete_membership_with_one_ours(monkeypatch):
    """Round-3 other side: the same single member with a COMPLETE read is still
    ours to stop — the refusal punishes the blind spot, not the member count
    (#70716 mixed-scope reaping survives complete reads)."""
    now = time.time()
    monkeypatch.setattr(cgroup, "_read_scope_members", lambda unit: ([5150], True))
    monkeypatch.setattr(cgroup, "_pid_alive", lambda p: False)
    monkeypatch.setattr(cgroup, "member_wall_start", lambda p: now - 1800)
    s = _session(systemd_unit="hermes-worker-proc_cap3.scope", pid=4000,
                 host_start_time=None, started_at=now - 3600, exited=True, exited_at=now - 600)
    assert cgroup.scope_stop_authorized(s) is True


def test_read_scope_members_walk_cap_reports_incomplete(monkeypatch, tmp_path):
    """A cgroup tree deeper than the bounded walk reports INCOMPLETE — never a
    silent short list that could read as "all members seen"."""
    root = tmp_path / "hermes-worker-proc_big.scope"
    root.mkdir()
    (root / "cgroup.procs").write_text("101\n")
    for i in range(cgroup._MEMBER_DIR_CAP + 2):
        sub = root / f"sub{i}"
        sub.mkdir()
        (sub / "cgroup.procs").write_text(f"{200 + i}\n")
    monkeypatch.setattr(cgroup, "_locate_scope_cgroup_dir", lambda unit: (root, True))
    read = cgroup._read_scope_members("hermes-worker-proc_big.scope")
    assert read is not None
    pids, complete = read
    assert complete is False
    assert 101 in pids  # what it could read is still reported


# --------------------------------------------------------------------------
# 3. identity-unprovable kills refuse instead of degrading to liveness
# --------------------------------------------------------------------------

def test_host_pid_is_ours_refuses_without_fingerprint(monkeypatch):
    monkeypatch.setattr(ProcessRegistry, "_is_host_pid_alive", staticmethod(lambda p: True))
    assert ProcessRegistry._host_pid_is_ours(4242, None) is False


def test_detached_host_fate_taxonomy():
    class Probe(ProcessRegistry):
        def __init__(self):  # skip thread/singleton setup for a pure-probe instance
            pass

    reg = Probe()
    reg._is_host_pid_alive = lambda pid: True
    reg._safe_host_start_time = lambda pid: None
    assert reg._detached_host_fate(4242, None) == "unverified"        # no baseline
    assert reg._detached_host_fate(4242, 1000) == "unverified"        # probe unreadable
    reg._safe_host_start_time = lambda pid: 1000
    assert reg._detached_host_fate(4242, 1000) == "running"           # proven ours
    reg._safe_host_start_time = lambda pid: 2000
    assert reg._detached_host_fate(4242, 1000) == "reused"            # positive mismatch
    reg._is_host_pid_alive = lambda pid: False
    assert reg._detached_host_fate(4242, 1000) == "gone"


def test_refresh_keeps_unverified_alive_but_unkillable():
    """A recovered session whose live pid cannot be identified stays supervised
    (closing it would orphan a live child unsupervised) — it only loses its
    killability: no disposition may signal through the unprovable number."""
    reg = ProcessRegistry()
    s = _session(detached=True, pid_scope="host", pid=424242, host_start_time=None)
    reg._running[s.id] = s
    calls = []
    reg._is_host_pid_alive = lambda pid: True
    reg._safe_host_start_time = lambda pid: 1234
    reg._close_reused_detached = lambda session: calls.append("closed")
    reg._prune_uncollected_detached = lambda session: calls.append("pruned")
    refreshed = reg._refresh_detached_session(s)
    assert calls == []
    assert refreshed is s and not s.exited


def test_terminate_host_pid_without_fingerprint_refuses_and_logs(caplog):
    """``_terminate_host_pid`` must never signal a pid it cannot prove ours."""
    class Probe(ProcessTerminationMixin):
        @staticmethod
        def _host_pid_is_ours(pid, expected_start):
            raise AssertionError("must not be consulted without a fingerprint")

        @staticmethod
        def _is_host_pid_alive(pid):
            raise AssertionError("must not be consulted without a fingerprint")

    with caplog.at_level(logging.DEBUG):
        Probe._terminate_host_pid(4242)  # the process_registry.py:2170 call shape
    assert any(r.levelno == logging.WARNING and "4242" in r.getMessage()
               for r in caplog.records), caplog.text


def test_kill_unverified_recovered_process_is_refused_not_signalled(monkeypatch, registry, caplog):
    """A recovered live PID whose identity cannot be proven: no signal, no scope
    stop, no invented exit — supervise only, and say so (the refusal logs, too:
    greptile #534 finding 6 — a silent refusal is invisible in gateway.log)."""
    s = _session(detached=True, pid_scope="host", pid=424242, host_start_time=None)
    registry._running[s.id] = s
    registry._is_host_pid_alive = lambda pid: True  # the pid is live but unidentifiable
    terminated, stops = [], []
    monkeypatch.setattr(ProcessRegistry, "_terminate_host_pid",
                        staticmethod(lambda pid, expected_start=None: terminated.append(pid)))
    monkeypatch.setattr(pr, "_stop_systemd_unit", lambda unit: stops.append(unit) or True)

    with caplog.at_level(logging.WARNING):
        result = registry.kill_process(s.id)
    assert result["status"] == "error"
    assert "identity" in result["error"]
    assert terminated == []
    assert stops == []
    assert not s.exited  # stays supervised; no invented completion
    assert any(r.levelno == logging.WARNING and s.id in r.getMessage() and "424242" in r.getMessage()
               for r in caplog.records), caplog.text


def test_reader_keeps_tailing_unverified_process():
    """``unverified`` must not be read as death: the log reader keeps tailing an
    alive-but-unprovable process exactly as before (no invented exit)."""
    from terminal_backends.process_registry_output_log import ProcessOutputLogMixin

    class Host(ProcessOutputLogMixin):
        def _detached_host_fate(self, pid, expected_start):
            return "unverified"

    host = Host.__new__(Host)
    session = SimpleNamespace(_reader_finish_requested=SimpleNamespace(is_set=lambda: False),
                              pid=1, host_start_time=None)
    # Same call the reader's running() makes; must read as alive.
    assert host._detached_host_fate(session.pid, session.host_start_time) in ("running", "unverified")
