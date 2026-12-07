"""t_0deb97a1: background jobs started by agent turns (managed workers) must get
their own memory-scoped cgroup, and a kill by that scope's cap must be visible in
the job's output and exit verdict instead of a silent ``-1 lost``.

Incident: four whole-suite test runs started via terminal(background=true) grew to
~43 GB inside the gateway's own cgroup and throttled the gateway for four hours.
"""
import pytest

import tools.process_registry as pr
import tools.process_registry_cgroup as cgroup
from tools.process_registry_cgroup import ProcessScopeOomMixin


class _Host(ProcessScopeOomMixin):
    """The mixin under test needs only a ProcessSession."""


@pytest.fixture(autouse=True)
def _no_real_journal(monkeypatch):
    monkeypatch.setattr(cgroup, "scope_oom_killed_journal", lambda unit: False)


def _session(**extra):
    session = pr.ProcessSession(id="proc_oomtest", command="pytest")
    for key, value in extra.items():
        setattr(session, key, value)
    return session


# --- scope OOM verdict -----------------------------------------------------

def test_verdict_without_scope_unit_passes_exit_through():
    host = _Host()
    assert host._scope_oom_verdict(_session(), 5) == (5, "exited", "")
    assert host._scope_oom_verdict(_session(), None) == (None, "exited", "")


def test_verdict_scope_oom_without_exit_record_is_memory_kill(monkeypatch):
    """Whole-scope OOM stop kills the wrapper shell before its exit trap: nothing was
    recorded, and ``-1 lost`` must not be the story the agent is told."""
    monkeypatch.setattr(cgroup, "scope_oom_killed", lambda unit: True)
    host = _Host()
    session = _session(systemd_unit="hermes-worker-proc_x.scope")
    assert host._scope_oom_verdict(session, None) == (137, "killed", "memory_limit")
    assert "memory cap" in session.output_buffer


def test_verdict_scope_oom_attributed_to_signal_death(monkeypatch):
    monkeypatch.setattr(cgroup, "scope_oom_killed", lambda unit: True)
    host = _Host()
    session = _session(systemd_unit="hermes-worker-proc_x.scope")
    assert host._scope_oom_verdict(session, -11) == (139, "killed", "memory_limit")


def test_verdict_scope_oom_survived_keeps_clean_exit_code(monkeypatch):
    """A member of the scope was OOM-killed but the job exited on its own feet:
    the code stands, the note explains the kill it witnessed."""
    monkeypatch.setattr(cgroup, "scope_oom_killed", lambda unit: True)
    host = _Host()
    session = _session(systemd_unit="hermes-worker-proc_x.scope")
    assert host._scope_oom_verdict(session, 0) == (0, "exited", "")
    assert "OOM" in session.output_buffer


def test_verdict_scope_without_oom_evidence_passes_exit_through(monkeypatch):
    """An unremarkable scope death with no recorded code stays the caller's
    business (the log reader maps it to ``-1 lost`` as before)."""
    monkeypatch.setattr(cgroup, "scope_oom_killed", lambda unit: False)
    host = _Host()
    session = _session(systemd_unit="hermes-worker-proc_x.scope")
    assert host._scope_oom_verdict(session, None) == (None, "exited", "")


def test_watch_latches_after_first_hit(monkeypatch):
    """The scope directory is collected shortly after the job dies; once seen, the
    verdict must not depend on the file still being there."""
    calls = []

    def fake(unit):
        calls.append(unit)
        return len(calls) == 1

    host = _Host()
    session = _session(systemd_unit="hermes-worker-proc_y.scope")
    monkeypatch.setattr(cgroup, "scope_oom_killed", fake)
    assert host._scope_oom_watch(session) is True
    assert host._scope_oom_watch(session) is True  # latched, no second read


def test_verdict_uses_journal_when_scope_already_collected(monkeypatch):
    """Live race: ``--collect`` unloads the failed scope milliseconds after the OOM
    stop, before any reader can read memory.events; the journal is the durable
    witness (verified against a real systemd-257 OOM stop)."""
    monkeypatch.setattr(cgroup, "scope_oom_killed", lambda unit: False)
    monkeypatch.setattr(cgroup, "scope_oom_killed_journal", lambda unit: True)
    host = _Host()
    session = _session(systemd_unit="hermes-worker-proc_z.scope")
    assert host._scope_oom_verdict(session, -9) == (137, "killed", "memory_limit")
    assert session._oom_seen is True


def test_journal_not_consulted_for_exits_that_are_not_death_shaped(monkeypatch):
    def spy(unit):
        raise AssertionError("journal must stay quiet for ordinary exit codes")

    monkeypatch.setattr(cgroup, "scope_oom_killed", lambda unit: False)
    monkeypatch.setattr(cgroup, "scope_oom_killed_journal", spy)
    host = _Host()
    assert host._scope_oom_verdict(_session(systemd_unit="hermes-worker-a.scope"), 0) \
        == (0, "exited", "")
    assert host._scope_oom_verdict(_session(systemd_unit="hermes-worker-b.scope"), 2) \
        == (2, "exited", "")


def test_oom_note_rides_the_output_log(tmp_path, monkeypatch):
    monkeypatch.setattr(cgroup, "scope_oom_killed", lambda unit: True)
    log = tmp_path / "proc_oomtest.log"
    log.write_text("collected 500 items\n", encoding="utf-8")
    host = _Host()
    session = _session(
        systemd_unit="hermes-worker-proc_x.scope",
        output_log=str(log), _scope_memory_max=4 * 1024 * 1024 * 1024)
    host._scope_oom_verdict(session, None)
    assert "4096 MiB" in log.read_text(encoding="utf-8")


# --- scope cgroup evidence ---------------------------------------------------

def test_scope_oom_killed_reads_memory_events(tmp_path, monkeypatch):
    scope = tmp_path / "user.slice" / "user-1000.slice" / "user@1000.service" / "app.slice"
    (scope / "hermes-worker-proc_x.scope").mkdir(parents=True)
    events = scope / "hermes-worker-proc_x.scope" / "memory.events"
    monkeypatch.setattr(cgroup, "_CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(
        cgroup, "_cgroup_of",
        lambda pid=None: "user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service")
    events.write_text(
        "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0\n", encoding="utf-8")
    assert cgroup.scope_oom_killed("hermes-worker-proc_x.scope") is False
    events.write_text(
        "low 0\nhigh 0\nmax 3\noom 1\noom_kill 1\noom_group_kill 0\n", encoding="utf-8")
    assert cgroup.scope_oom_killed("hermes-worker-proc_x.scope") is True
    # A collected scope is not evidence of anything.
    assert cgroup.scope_oom_killed("hermes-worker-proc_gone.scope") is False


# --- the widened gateway-cgroup gate ------------------------------------------

def test_gate_true_for_the_gateway_itself(monkeypatch):
    monkeypatch.setattr(pr, "_is_supervised_gateway_process", lambda: True)
    assert cgroup.runs_under_supervised_gateway() is True


def test_gate_true_for_worker_sharing_the_gateway_cgroup(monkeypatch):
    """The incident shape: a managed worker (env markers inherited, NOT the gateway
    PID) inside ``hermes-gateway.service``'s cgroup."""
    monkeypatch.setattr(pr, "_is_supervised_gateway_process", lambda: False)
    monkeypatch.setenv("_HERMES_GATEWAY", "1")
    monkeypatch.setattr("gateway.restart.is_supervised_gateway_launch", lambda: True)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda cleanup_stale=False: 999)
    same = "user.slice/user-1000.slice/user@1000.service/app.slice/hermes-gateway.service"
    monkeypatch.setattr(cgroup, "_cgroup_of", lambda pid=None: same)
    assert cgroup.runs_under_supervised_gateway() is True


def test_gate_false_when_cgroup_differs_or_markers_missing(monkeypatch):
    monkeypatch.setattr(pr, "_is_supervised_gateway_process", lambda: False)
    monkeypatch.setattr("gateway.restart.is_supervised_gateway_launch", lambda: True)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda cleanup_stale=False: 999)
    monkeypatch.setenv("_HERMES_GATEWAY", "1")
    monkeypatch.setattr(cgroup, "_cgroup_of", lambda pid=None: "")
    assert cgroup.runs_under_supervised_gateway() is False

    def by_pid(pid=None):
        return "app.slice/hermes-gateway.service" if pid == 999 else "something/else.scope"

    monkeypatch.setattr(cgroup, "_cgroup_of", by_pid)
    assert cgroup.runs_under_supervised_gateway() is False

    monkeypatch.delenv("_HERMES_GATEWAY", raising=False)
    assert cgroup.runs_under_supervised_gateway() is False


# --- _scope_argv wiring --------------------------------------------------------

def test_scope_argv_wraps_a_worker_job_in_the_gateway_cgroup(monkeypatch):
    registry = pr.ProcessRegistry()
    session = _session()
    monkeypatch.setattr(pr, "_IS_LINUX", True)
    monkeypatch.setattr(pr, "_runs_under_supervised_gateway", lambda: True)
    monkeypatch.setattr(pr, "_systemd_run_user_scope_available", lambda: True)
    monkeypatch.setattr(pr, "_find_shell", lambda: "/bin/bash")
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
    argv = registry._scope_argv(session, "pytest -q", session.id, "Pipe")
    assert argv[0].endswith("systemd-run")
    assert session.systemd_unit == f"hermes-worker-{session.id}.scope"
    assert session._scope_memory_max >= cgroup._MIN_WORKER_MEMORY_MAX_BYTES
    assert f"MemoryMax={session._scope_memory_max}" in argv
    # Swap would turn the cap into throttling instead of an OOM kill (live-measured).
    assert "MemorySwapMax=0" in argv


def test_scope_argv_unwrapped_outside_the_gateway_cgroup(monkeypatch):
    registry = pr.ProcessRegistry()
    session = _session()
    monkeypatch.setattr(pr, "_IS_LINUX", True)
    monkeypatch.setattr(pr, "_runs_under_supervised_gateway", lambda: False)
    monkeypatch.setattr(pr, "_find_shell", lambda: "/bin/bash")
    argv = registry._scope_argv(session, "pytest -q", session.id, "Pipe")
    assert argv == ["/bin/bash", "-lic", "set +m; pytest -q"]
    assert session.systemd_unit == ""


# --- per-job cap sizing --------------------------------------------------------

def _no_cgroup_limit(monkeypatch):
    monkeypatch.setattr(
        cgroup.Path, "read_text",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("no cgroup")))


def _fake_phys(monkeypatch, total_bytes):
    monkeypatch.setattr(
        cgroup.os, "sysconf",
        lambda name: 16384 if name == "SC_PAGE_SIZE" else total_bytes // 16384)


def test_config_key_raises_the_per_job_cap(monkeypatch):
    monkeypatch.delenv("TERMINAL_LOCAL_MEMORY_MAX_MB", raising=False)
    _no_cgroup_limit(monkeypatch)
    _fake_phys(monkeypatch, 64 * 1024 ** 3)
    monkeypatch.setattr(cgroup, "_config_memory_max_mb", lambda: 8192)
    assert pr._worker_memory_max_bytes() == 8192 * 1024 * 1024


def test_default_cap_is_four_gib_not_raised_by_incident_reflex(monkeypatch):
    monkeypatch.delenv("TERMINAL_LOCAL_MEMORY_MAX_MB", raising=False)
    _no_cgroup_limit(monkeypatch)
    _fake_phys(monkeypatch, 64 * 1024 ** 3)
    monkeypatch.setattr(cgroup, "_config_memory_max_mb", lambda: cgroup._DEFAULT_MEMORY_MAX_MB)
    assert pr._worker_memory_max_bytes() == 4 * 1024 ** 3


def test_config_cannot_widen_past_half_of_physical_ram(monkeypatch):
    monkeypatch.delenv("TERMINAL_LOCAL_MEMORY_MAX_MB", raising=False)
    _no_cgroup_limit(monkeypatch)
    _fake_phys(monkeypatch, 2 * 1024 ** 3)
    monkeypatch.setattr(cgroup, "_config_memory_max_mb", lambda: 16384)
    assert pr._worker_memory_max_bytes() == 1024 * 1024 * 1024


def test_env_override_still_only_tightens(monkeypatch):
    monkeypatch.setenv("TERMINAL_LOCAL_MEMORY_MAX_MB", "512")
    _no_cgroup_limit(monkeypatch)
    _fake_phys(monkeypatch, 64 * 1024 ** 3)
    monkeypatch.setattr(cgroup, "_config_memory_max_mb", lambda: 8192)
    assert pr._worker_memory_max_bytes() == 512 * 1024 * 1024


def test_config_yaml_knob_is_read_without_seeded_default(monkeypatch):
    """terminal.local_memory_max_mb has no seeded DEFAULT_CONFIG entry
    (config_defaults.py is at its FILE_LINES cap; the schema treats unseeded
    runtime knobs as valid) — config.yaml still drives the cap."""
    import hermes_cli.config as cfgmod

    monkeypatch.setattr(
        cfgmod, "read_raw_config", lambda: {"terminal": {"local_memory_max_mb": 2048}})
    assert cgroup._config_memory_max_mb() == 2048
    monkeypatch.setattr(cfgmod, "read_raw_config", dict)
    assert cgroup._config_memory_max_mb() == cgroup._DEFAULT_MEMORY_MAX_MB


def test_worker_memory_limit_caps_oversized_local_guard_override(monkeypatch):
    """An oversized TERMINAL_LOCAL_MEMORY_MAX_MB cannot widen the cap; with no cgroup and
    no sysconf candidates the code default answers. Moved from tests/tools/test_process_registry.py
    for that file's line cap (t_19d1fd72); the registry binding must survive the module split."""
    from gateway import systemd_scope

    monkeypatch.setenv("TERMINAL_LOCAL_MEMORY_MAX_MB", "999999")
    monkeypatch.setattr(
        systemd_scope.Path,
        "read_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("no cgroup")),
    )
    monkeypatch.setattr(
        systemd_scope.os,
        "sysconf",
        lambda *_args: (_ for _ in ()).throw(OSError("no sysconf")),
    )

    assert systemd_scope._worker_memory_max_bytes() == systemd_scope._DEFAULT_WORKER_MEMORY_MAX_BYTES
    from tools import process_registry as pr  # health: allow PLC0415 -- deliberate lazy import mirroring the nmm test style; a top-level tools import would fight the suite's import order

    assert pr._worker_memory_max_bytes is systemd_scope._worker_memory_max_bytes
    assert pr._worker_memory_max_bytes() == 1024 * 1024 * 1024  # no candidates: the code default
