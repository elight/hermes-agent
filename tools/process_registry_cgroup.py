"""cgroup isolation helpers for local background jobs (incident t_0deb97a1).

Three related jobs, kept out of ``process_registry.py`` (which is at its file-size
budget) so the registry shrinks rather than grows:

* the per-job ``MemoryMax`` sizing for a job's transient systemd scope, now with the
  ``terminal.local_memory_max_mb`` config knob;
* the gate deciding whether THIS process runs inside the supervised gateway's cgroup —
  the strict PID-identity check in ``process_registry._is_supervised_gateway_process``
  identifies only the gateway itself, which let a whole-suite test run started by a
  ``agent.managed_worker`` land in the gateway's own cgroup unthrottled and stall the
  gateway for four hours (t_0deb97a1);
* the OOM evidence: after a scoped job dies, ``memory.events`` in the scope's cgroup
  directory says whether the kernel OOM-killed it, which is what turns a silent
  ``exit -1 (lost)`` into "killed: over the per-job memory cap".
"""

import logging
import os
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_MIN_WORKER_MEMORY_MAX_BYTES = 64 * 1024 * 1024
_DEFAULT_WORKER_MEMORY_MAX_BYTES = 1024 * 1024 * 1024
# config.yaml ``terminal.local_memory_max_mb`` default: what the old hard cap allowed.
# Raising it is a written operator decision, never an incident reflex: during t_0deb97a1
# raising the gateway cgroup from 20 GiB to 40 GiB made the stall strictly worse.
_DEFAULT_MEMORY_MAX_MB = 4096
# cgroup-v2 mount point; a module constant so tests can point scope lookups at a tree.
_CGROUP_ROOT = Path("/sys/fs/cgroup")


def _config_memory_max_mb() -> int:
    """``terminal.local_memory_max_mb`` from config.yaml; default when unset/unreadable."""
    try:
        from hermes_cli.config import DEFAULT_CONFIG, cfg_get, read_raw_config  # health: allow PLC0415 -- upstream merge step (t_4bb51fc3): upstream's import placement kept verbatim in landed payload

        value = cfg_get(read_raw_config(), "terminal", "local_memory_max_mb")
        if value is None:
            value = DEFAULT_CONFIG.get("terminal", {}).get(
                "local_memory_max_mb", _DEFAULT_MEMORY_MAX_MB)
        return max(int(value), 1)
    except Exception:  # health: allow BLE001 -- config reads raise arbitrarily on broken files; every registry path must fall back, never crash (same doctrine as ProcessRegistry._config_value callers)
        return _DEFAULT_MEMORY_MAX_MB


# Scope CPU weight (t_bf3a5f0f): the 2026-12-09 voice-path incident was a
# worker-scope launch convoy that starved the gateway/serve slice. Worker
# scopes ask for half the default weight so the scheduler lets interactive
# hermes units run first UNDER CONTENTION; an idle host never consults
# weights, so there is no idle cost.
_DEFAULT_WORKER_CPU_WEIGHT = 50
_MAX_CPU_WEIGHT = 10000
# Flipped True by the systemd-run probe when the host's systemd rejects
# ``CPUWeight=`` (cpu controller not available for transient scopes); the
# drop is sticky for the process lifetime, same pattern as
# ``_SYSTEMD_RUN_NO_EXPAND`` for ``--expand-environment``.
_CPU_WEIGHT_REJECTED = False


def _worker_cpu_weight() -> int:
    """``process.worker_cpu_weight`` from config.yaml; 0 disables the property.

    Runtime knob without a DEFAULT_CONFIG entry (same doctrine as
    ``terminal.local_memory_max_mb``): unset/unreadable reads 50; values are
    clamped into systemd's 1..10000 range.
    """
    try:
        from hermes_cli.config import cfg_get, read_raw_config  # health: allow PLC0415 -- upstream merge step (t_3e32c67d): upstream's import placement kept verbatim in landed payload (same doctrine as the line-38 read above)

        value = cfg_get(read_raw_config(), "process", "worker_cpu_weight")
        if value is None:
            return _DEFAULT_WORKER_CPU_WEIGHT
        weight = int(value)
    except Exception:  # health: allow BLE001 -- config reads raise arbitrarily on broken files; every registry path must fall back, never crash (same doctrine as _config_memory_max_mb)
        return _DEFAULT_WORKER_CPU_WEIGHT
    if weight <= 0:
        return 0
    return min(weight, _MAX_CPU_WEIGHT)


def cpu_weight_properties() -> list[str]:
    """``--property CPUWeight=...`` argv fragment for worker/probe scopes.

    Empty when disabled (config 0 / non-positive) or once the probe has seen
    this host's systemd reject the property.
    """
    if _CPU_WEIGHT_REJECTED:
        return []
    weight = _worker_cpu_weight()
    if weight <= 0:
        return []
    return ["--property", f"CPUWeight={weight}"]


def note_cpu_weight_rejection(stderr: bytes) -> bool:
    """True when a failed ``systemd-run`` stderr shows it rejected ``CPUWeight=``.

    Sticky-drop on the first sighting (re-probes keep it dropped) so hosts
    without the cpu controller keep spawning scoped workers, just unweighted.
    """
    global _CPU_WEIGHT_REJECTED
    if _CPU_WEIGHT_REJECTED or b"CPUWeight" not in (stderr or b""):
        return False
    _CPU_WEIGHT_REJECTED = True
    logger.warning(
        "systemd-run rejected CPUWeight= (cpu controller unavailable?); "
        "worker scopes launch unweighted for this process lifetime")
    return True


# systemd >= 253 accepts OOMPolicy= on a transient scope; < 253 rejects it
# (systemd#102486), so the probe drops it on rejection exactly like CPUWeight.
# Worker scopes ask for continue: the kernel memcg OOM killer reaps the biggest
# process in the scope when it hits MemoryMax, and DefaultOOMPolicy=stop then
# tears down the WHOLE scope — killing a healthy worker as collateral when a
# memory-hungry child dies (t_3d265682). Measured on systemd 257: the continue
# leg survives the child OOM kill (rc=0); the stop leg is torn down (rc=143).
_OOM_POLICY_REJECTED = False


def oom_policy_properties() -> list[str]:
    """``--property OOMPolicy=continue`` for worker/probe scopes.

    Empty once the probe has seen this host's systemd reject the property
    (transient scopes on systemd < 253), so old hosts keep spawning scoped
    workers, just with the default OOMPolicy.
    """
    if _OOM_POLICY_REJECTED:
        return []
    return ["--property", "OOMPolicy=continue"]


def optional_scope_properties() -> list[str]:
    """The scope properties a host may reject, in emission order.

    ``CPUWeight=`` (no cpu controller) and ``OOMPolicy=`` (systemd < 253) are
    best-effort: each is dropped on rejection so the scope itself still spawns.
    One fragment keeps ``process_registry._systemd_scope_argv`` — a
    FILE_LINES-frozen module — flat while the OOMPolicy knob is added.
    """
    return [*cpu_weight_properties(), *oom_policy_properties()]


def note_oom_policy_rejection(stderr: bytes) -> bool:
    """True when a failed ``systemd-run`` stderr shows it rejected ``OOMPolicy=``.

    Sticky-drop on the first sighting (re-probes keep it dropped) so hosts
    without OOMPolicy support keep spawning scoped workers.
    """
    global _OOM_POLICY_REJECTED
    if _OOM_POLICY_REJECTED or b"OOMPolicy" not in (stderr or b""):
        return False
    _OOM_POLICY_REJECTED = True
    logger.warning(
        "systemd-run rejected OOMPolicy= (systemd < 253 for transient scopes?); "
        "worker scopes launch with the default OOMPolicy for this process lifetime")
    return True


def note_scope_property_rejection(stderr: bytes) -> bool:
    """True when a failed ``systemd-run`` stderr shows it rejected a scope
    property (``CPUWeight=`` or ``OOMPolicy=``).

    Both are checked on every call — no short-circuit — so a host reporting both
    rejections in one stderr drops both at once. Each drop is sticky.
    """
    cpu_dropped = note_cpu_weight_rejection(stderr)
    oom_dropped = note_oom_policy_rejection(stderr)
    return cpu_dropped or oom_dropped


# 1Password CLI daemon guard (t_7ecb3de3). A worker that runs ``op`` with session
# caching (the default on UNIX) can spawn ``op daemon`` -- the cache RPC daemon --
# INSIDE its transient scope. The daemon detaches and outlives the worker, keeping
# the scope unit alive (``--collect`` cannot clean a scope with members): one such
# scope sat 4.9 days holding a dead cron execution's cgroup. ``OP_CACHE=false`` is
# the documented switch (op --help: ``--cache`` ... "set via the OP_CACHE
# environment variable") that keeps an ``op`` call off the cache entirely, so it
# never connects to or spawns the daemon. Off by default because it also removes
# cached-session reuse for ``op`` calls made inside workers -- flipping it is an
# operator decision made per host, never a spawn-time surprise.
def op_daemon_guard_env(env: Optional[dict]) -> Optional[dict]:
    """Add the ``op`` daemon guard to a worker's env when
    ``process.op_daemon_guard`` is true; byte-identical env when not.

    ``None`` means the child inherits the process env (single-profile session
    workers); guarding that shape copies the environ so inheritance survives.
    """
    try:
        from hermes_cli.config import cfg_get, read_raw_config  # health: allow PLC0415 -- upstream merge step (t_3e32c67d): upstream's import placement kept verbatim in landed payload (same doctrine as the line-38 read above)

        if not cfg_get(read_raw_config(), "process", "op_daemon_guard"):
            return env
    except Exception:  # health: allow BLE001 -- config reads raise arbitrarily on broken files; every registry path must fall back, never crash (same doctrine as _config_memory_max_mb)
        return env
    if env is None:
        env = dict(os.environ)
    env["OP_CACHE"] = "false"
    return env


def _worker_memory_max_bytes() -> int:
    """Finite per-job cgroup limit that can never widen host risk.

    ``terminal.local_memory_max_mb`` (config.yaml) states the desired cap; the
    host-safe bound (min of this process's cgroup-v2 ``memory.max`` and half of
    physical RAM) may only LOWER it. ``TERMINAL_LOCAL_MEMORY_MAX_MB`` (env, PR
    #57121) still composes: it may tighten further, never widen. No seeded
    DEFAULT_CONFIG entry: config_defaults.py is at its FILE_LINES cap and the
    schema treats runtime knobs without a default as valid (a unset key reads the
    4 GiB code default; setting it in config.yaml is honoured).
    """
    override_bound: Optional[int] = None
    override = os.getenv("TERMINAL_LOCAL_MEMORY_MAX_MB", "").strip()
    if override:
        try:
            parsed = int(override) * 1024 * 1024
        except ValueError:
            parsed = -1
        if parsed >= _MIN_WORKER_MEMORY_MAX_BYTES:
            override_bound = parsed
        else:
            logger.warning(
                "Ignoring invalid TERMINAL_LOCAL_MEMORY_MAX_MB=%r; "
                "expected an integer representing at least %d MiB",
                override, _MIN_WORKER_MEMORY_MAX_BYTES // (1024 * 1024))
    candidates: list[int] = []
    try:
        for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines():
            if line.startswith("0::"):
                relative = line.partition("::")[2].lstrip("/")
                raw_limit = (
                    Path("/sys/fs/cgroup") / relative / "memory.max"
                ).read_text(encoding="utf-8-sig").strip()
                if raw_limit.isdigit():
                    cgroup_limit = int(raw_limit)
                    if cgroup_limit >= _MIN_WORKER_MEMORY_MAX_BYTES:
                        candidates.append(cgroup_limit)
                break
    except (OSError, ValueError):
        pass

    try:
        physical_bytes = int(os.sysconf("SC_PHYS_PAGES")) * int(
            os.sysconf("SC_PAGE_SIZE")
        )
        physical_bound = max(_MIN_WORKER_MEMORY_MAX_BYTES, physical_bytes // 2)
        candidates.append(physical_bound)
    except (OSError, ValueError, TypeError):
        pass
    safe_bound = min(candidates) if candidates else _DEFAULT_WORKER_MEMORY_MAX_BYTES
    bound = min(_config_memory_max_mb() * 1024 * 1024, safe_bound)
    return min(override_bound, bound) if override_bound else bound


def _cgroup_of(pid: Optional[int] = None) -> str:
    """cgroup-v2 relative path of *pid* (self when None); "" when unreadable."""
    try:
        for line in Path(f"/proc/{pid or 'self'}/cgroup").read_text(encoding="utf-8").splitlines():
            if line.startswith("0::"):
                return line.partition("::")[2].strip("/")
    except OSError:
        pass
    return ""


def scope_unit_name(unit_suffix: str) -> str:
    """The transient unit name a scoped spawn will get for *unit_suffix*.

    The unit is minted by ``tools.process_registry._build_systemd_scope_argv`` as
    ``hermes-worker-<suffix>`` (the wrapper is created before ``Popen``, so owners
    cannot read the name off the child); this is the mirror owners (warm pool,
    session cold path) and ``gateway.worker_scope_reaper`` match against.
    ``tests/tools/test_process_registry_scope_mirror.py`` pins the mirror: if the
    mint ever drifts, that test fails before a scope can escape the reaper.
    """
    return f"hermes-worker-{unit_suffix}"


def runs_under_supervised_gateway() -> bool:
    """True when this process runs INSIDE the supervised gateway's cgroup.

    Covers the gateway itself and every descendant whose runaway memory throttles
    the gateway with it — ``agent.managed_worker`` interpreters (where agent turns
    run their tools since the multiplex change) and CLIs started from gateway
    terminal tools. ``_is_supervised_gateway_process`` deliberately requires the
    PID to BE the gateway (restart-safe scopes must not attach to grandchildren);
    for memory isolation the enclosing cgroup, not the PID, is the boundary that
    matters — an unscoped job in the gateway's cgroup stalled the gateway for four
    hours while every check believed it was isolated (t_0deb97a1)."""
    from terminal_backends.process_registry import _is_supervised_gateway_process  # health: allow PLC0415 -- upstream merge step (t_4bb51fc3): upstream's import placement kept verbatim in landed payload

    if _is_supervised_gateway_process():
        return True
    if os.environ.get("_HERMES_GATEWAY") != "1":
        return False
    try:
        from gateway.restart import is_supervised_gateway_launch  # health: allow PLC0415 -- upstream merge step (t_4bb51fc3): upstream's import placement kept verbatim in landed payload
        from gateway.status import get_running_pid  # health: allow PLC0415 -- upstream merge step (t_4bb51fc3): upstream's import placement kept verbatim in landed payload

        if not is_supervised_gateway_launch():
            return False
        gateway_pid = get_running_pid(cleanup_stale=False)
        if not gateway_pid or gateway_pid == os.getpid():
            return False
        mine = _cgroup_of()
        return bool(mine) and mine == _cgroup_of(gateway_pid)
    except Exception:
        logger.debug("gateway-cgroup ancestry check failed", exc_info=True)
        return False


def scope_cgroup_dir(unit: str) -> Optional[Path]:
    """A transient scope's cgroup-v2 directory, or None when it is gone.

    ``systemd-run --user --scope`` places the scope unit as a sibling of the
    caller's unit inside the caller's slice (verified live: a scope created from
    ``hermes-gateway.service`` appears at ``app.slice/<unit>.scope``), so the
    parent directory of this process's own cgroup is the first candidate; a
    caller that is itself a slice (no unit leaf) gets its own directory."""
    relative = _cgroup_of()
    if not relative or "/" not in relative:
        return None
    root = _CGROUP_ROOT
    unit = unit if unit.endswith(".scope") else f"{unit}.scope"
    for candidate in (root / Path(relative).parent / unit, root / relative / unit):
        if (candidate / "memory.events").is_file():
            return candidate
    return None


def scope_oom_killed(unit: str) -> bool:
    """True when the scope's cgroup recorded a kernel OOM kill (``memory.events``
    ``oom_kill`` >= 1). One small file read; the reader ticks sample it so evidence
    survives the scope's collection shortly after the job dies."""
    directory = scope_cgroup_dir(unit)
    if directory is None:
        return False
    try:
        for line in (directory / "memory.events").read_text(encoding="utf-8-sig").splitlines():
            if line.startswith("oom_kill"):
                return int(line.split()[1]) >= 1
    except (OSError, ValueError, IndexError):
        return False
    return False


def scope_oom_killed_journal(unit: str) -> bool:
    """OOM evidence from the user journal, for the whole-scope death case.

    ``--collect`` unloads a failed transient scope milliseconds after the kernel OOM
    stop — before an exit reader (or a 0.2s tick) can read ``memory.events``. The
    journal outlives the unit (``"A process of this unit has been killed by the OOM
    killer."`` / ``"Failed with result 'oom-kill'"``, verified live on systemd 257,
    t_0deb97a1). Rare-call only: the verdict asks after a death-shaped exit code."""
    import shutil  # health: allow PLC0415 -- upstream merge step (t_4bb51fc3): upstream's import placement kept verbatim in landed payload
    import subprocess  # health: allow PLC0415 -- upstream merge step (t_4bb51fc3): upstream's import placement kept verbatim in landed payload

    if shutil.which("journalctl") is None:
        return False
    try:
        result = subprocess.run(
            # -n 200, not -n 20: a scope that logs a burst AFTER its OOM line
            # (shell traps, runtime flushes) would push the evidence past a
            # small tail window (t_f96e9788 review nit). ``--output=cat`` keeps
            # 200 lines cheap, and this runs only after a death-shaped exit code.
            ["journalctl", "--user", "-u", unit, "-n", "200", "--no-pager", "--output=cat"],
            stdin=subprocess.DEVNULL,  # house rule: no child inherits our TTY stdin
            capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "OOM killer" in result.stdout or "oom-kill" in result.stdout


class ProcessScopeOomMixin:
    """Surface a scope's OOM kill in the job's output and exit verdict.

    The subclass supplies nothing; these methods work on the ``ProcessSession``
    fields ``systemd_unit``, ``_oom_seen``, ``_scope_memory_max``, ``output_log``.
    """

    def _scope_oom_watch(self, session) -> bool:
        """Sample the scope's OOM counter (latched once seen: the scope directory
        disappears with ``--collect`` shortly after the job dies)."""
        if session.systemd_unit and not session._oom_seen:
            session._oom_seen = scope_oom_killed(session.systemd_unit)
        return session._oom_seen

    def _scope_oom_note(self, session) -> None:
        cap_mb = session._scope_memory_max // (1024 * 1024) if session._scope_memory_max else 0
        cap_text = f"{cap_mb} MiB" if cap_mb else "the configured limit"
        note = (
            f"\n[hermes] The job's systemd scope ({session.systemd_unit}) exceeded "
            f"its memory cap ({cap_text}) and was killed by the kernel OOM killer. "
            "A whole-suite test run is the usual cause; run test files in separate "
            "processes instead. Raise the cap with terminal.local_memory_max_mb in "
            "config.yaml if this job legitimately needs more.\n"
        )
        session.append_output(note)
        if session.output_log:
            try:
                with open(session.output_log, "a", encoding="utf-8") as fh:
                    fh.write(note)
            except OSError:
                pass

    def _scope_oom_verdict(self, session, code) -> tuple:
        """(exit_code, completion_reason, termination_source) for ``_finish_exited``,
        translating a memory-cap death into a named exit instead of a silent one.

        When the kernel stops the whole scope, the wrapper shell dies before its
        exit trap runs, so ``code`` is None (nothing recorded) or a signal death:
        the job must not read as a mysterious ``-1 lost``. The latched counter wins;
        a death-shaped code with an unlatched counter asks the journal, because
        ``--collect`` reaps the scope's ``memory.events`` faster than any reader
        can poll it. A job that exited on its own feet keeps its code (the note
        still explains the OOM kill it survived)."""
        if not session.systemd_unit:
            return code, "exited", ""
        evidence = self._scope_oom_watch(session)
        if not evidence and (code is None or code < 0 or code == 137):
            if scope_oom_killed_journal(session.systemd_unit):
                session._oom_seen = True
                evidence = True
        if evidence:
            self._scope_oom_note(session)
            if code is None or code in (-9, 137):
                return 137, "killed", "memory_limit"
            if code < 0:
                return 128 - code, "killed", "memory_limit"
        return code, "exited", ""



def _stop_systemd_unit(unit_name: str, *, no_block: bool = False) -> bool:
    """Compatibility entry point for the scope stop owned by ``gateway.systemd_scope``.

    The canonical implementation keeps ``no_block`` for shutdown callers and emits the
    membership audit added by PR #534. Session killers still call ``scope_stop_authorized``
    before reaching this wrapper; this function itself only performs the requested stop.
    """
    from gateway.systemd_scope import _stop_systemd_unit as _stop_gateway_unit  # health: allow PLC0415 -- upstream merge step (t_52020f03): lazy compatibility wrapper avoids the gateway/systemd_scope-cgroup import cycle

    return _stop_gateway_unit(unit_name, no_block=no_block)


# --------------------------------------------------------------------------
# Scope membership and the targeted-stop decision (t_f9d1e6b0)
# --------------------------------------------------------------------------
#
# Incident (t_e2ff1836): a stale worker-session record was killed; its scope unit
# still existed, systemd stopped it, and every process inside the cgroup — an
# unrelated pytest tree that had joined the same scope later — died with rc=137.
# A blanket scope stop is a tree-wide SIGKILL; it is only safe when its members
# can be shown to belong to the session whose record is being cleaned.

_MEMBER_DIR_CAP = 32
_MEMBER_LOG_CAP = 8
# Birth margin: the scope wrapper is created a breath before the recorded spawn
# timestamp; allow clock/jitter room below the session's ``started_at``.
_SCOPE_OWNERSHIP_FLOOR_SLACK_SECONDS = 5.0
# Exit margin: the registry learns ``exited_at`` when a poller/reader observes the
# death, which can lag the real exit; children born just before death are ours.
_SCOPE_STOP_EXIT_GRACE_SECONDS = 60.0


def _locate_scope_cgroup_dir(unit: str) -> tuple[Optional[Path], bool]:
    """``(scope cgroup dir or None, membership_certain)``.

    Certain-absent (``None, True``) means the unit's cgroup is confirmed not there
    (already collected): the scope provably has no members. ``None, False`` is the
    unknown case — this process's own cgroup path is unreadable, or the scope dir
    exists but its ``cgroup.procs`` cannot be probed — where emptiness proves
    nothing and an authorization decision must fail closed (t_52020f03)."""
    relative = _cgroup_of()
    if not relative or "/" not in relative:
        return None, False
    root = _CGROUP_ROOT
    unit = unit if unit.endswith(".scope") else f"{unit}.scope"
    dir_exists = False
    for candidate in (root / Path(relative).parent / unit, root / relative / unit):
        if (candidate / "cgroup.procs").is_file():
            return candidate, True
        dir_exists = dir_exists or candidate.is_dir()
    return (None, False) if dir_exists else (None, True)


def _read_scope_members(unit: str) -> Optional[tuple[list[int], bool]]:
    """``(sorted pids, walk complete)`` for the scope, or None when membership is
    unknowable. A capped walk, an unreadable ``cgroup.procs``, or an unreadable
    subdirectory all read as INCOMPLETE — never as an empty set (t_52020f03: a
    truncated read must not masquerade as "no members" and authorise a stop)."""
    directory, certain = _locate_scope_cgroup_dir(unit)
    if not certain:
        return None
    if directory is None:
        return [], True  # collected: confirmed empty
    pids: list[int] = []
    complete = True
    stack, dirs_left = [directory], _MEMBER_DIR_CAP
    while stack:
        if not dirs_left:
            complete = False  # cap hit: subgroups below this were never read
            break
        current = stack.pop()
        dirs_left -= 1
        try:
            pids.extend(int(line) for line in
                        (current / "cgroup.procs").read_text(encoding="utf-8-sig").split()
                        if line.strip())
        except (OSError, ValueError):
            complete = False  # a unit unloading mid-walk: what we cannot read, we cannot rule out
        try:
            stack.extend(entry for entry in current.iterdir() if entry.is_dir())
        except OSError:
            complete = False
    return sorted(set(pids)), complete


def scope_member_pids(unit: str) -> list[int]:
    """Every pid inside the scope's cgroup (subgroups included; bounded walk).

    This is a visibility read only: an unknown or truncated read is reported here
    as the pids that WERE seen. Authorization never reads visibility alone — it
    goes through ``scope_stop_authorized_for``, which performs ONE bounded
    ``_read_scope_members`` read and fails closed unless the read was complete
    (t_52020f03: two separate reads could describe two different membership
    states — the skew greptile #534 round 3 named). Mirrors
    ``gateway.worker_scope_reaper``, which delegates here so both readers share one
    walk."""
    read = _read_scope_members(unit)
    return read[0] if read else []


def _pid_alive(pid: int) -> bool:
    from gateway.status import _pid_exists  # health: allow PLC0415 -- upstream merge step (t_52020f03): call-time PID probe keeps gateway.status out of cgroup initialization

    return _pid_exists(pid)


def _recorded_start_time(pid: int) -> Optional[int]:
    from gateway.status import get_process_start_time  # health: allow PLC0415 -- upstream merge step (t_52020f03): call-time fingerprint probe keeps gateway.status out of cgroup initialization

    return get_process_start_time(pid)


def member_wall_start(pid: int) -> Optional[float]:
    """Wall-clock birth of a pid, or None when unreadable. An unreadable birth
    proves nothing: the caller must treat that member as unprovable, never as ours."""
    try:
        import psutil  # health: allow PLC0415 -- upstream merge step (t_52020f03): optional probe dependency; missing psutil must return unknown

        return psutil.Process(pid).create_time()
    except Exception:  # health: allow BLE001 -- an unreadable birth is not proof of ownership
        return None


def pid_is_descendant(pid: int, ancestor_pid: int, max_depth: int = 24) -> bool:
    """True when ``pid``'s live parent chain reaches ``ancestor_pid``."""
    try:
        import psutil  # health: allow PLC0415 -- upstream merge step (t_52020f03): optional ancestry dependency; unreadable psutil must fail closed to False

        proc = psutil.Process(pid)
        for _ in range(max_depth):
            parent = proc.parent()
            if parent is None:
                return False
            if parent.pid == ancestor_pid:
                return True
            proc = parent
    except Exception:  # health: allow BLE001 -- unreadable ancestry proves nothing
        return False
    return False


def _pid_list_shape(pids: list[int]) -> str:
    if not pids:
        return "no members"
    shown = ", ".join(str(p) for p in pids[:_MEMBER_LOG_CAP])
    return shown if len(pids) <= _MEMBER_LOG_CAP else f"{shown} … +{len(pids) - _MEMBER_LOG_CAP} more"


def scope_foreign_members(
    unit: str,
    *,
    started_at: Optional[float] = None,
    exited_at: Optional[float] = None,
    session_exited: bool = True,
    root_pid: Optional[int] = None,
    root_start: Optional[int] = None,
) -> tuple[list[int], list[int], bool]:
    """Split a scope's members into ``(all, unprovable, membership_read_complete)``.

    A member is provably ours on any of three proofs: it is the session root and the
    root's own start-time fingerprint matches (liveness alone is not proof — a
    recycled root would vouch for every stranger it now parents, t_52020f03); it is
    a live descendant of that fingerprint-verified root; or its birth falls inside
    the session's lifetime window (floor ``started_at``; ceiling ``exited_at`` plus
    grace — while the session has not exited the ceiling is open). Anything else is
    UNPROVABLE, which is not proof of foreignness: a stop is refused when no
    member is provably ours, and equally when the read is incomplete —
    ``membership_read_complete`` False means hidden members may exist, and even
    a visible provably-ours member cannot vouch for what the walk never saw
    (round 3, greptile thread 4995319963)."""
    read = _read_scope_members(unit)
    if read is None:
        # Membership unknowable: no sight at all. Reported as the empty-and-
        # incomplete shape so every caller fails closed (t_52020f03).
        return [], [], False
    members, complete = read
    if not members:
        return [], [], complete
    # The root vouches for its descendants only after its OWN identity is proven:
    # a recycled PID that merely looks alive would otherwise certify its new,
    # unrelated children as session-owned (greptile #534 finding 1).
    root_live = bool(root_pid) and root_start is not None and _pid_alive(root_pid) \
        and _recorded_start_time(root_pid) == root_start
    if not session_exited:
        upper: Optional[float] = time.time() + _SCOPE_STOP_EXIT_GRACE_SECONDS
    elif exited_at:
        upper = exited_at + _SCOPE_STOP_EXIT_GRACE_SECONDS
    else:
        upper = None  # exited but the exit was never timestamped: no ceiling to prove against
    lower = started_at - _SCOPE_OWNERSHIP_FLOOR_SLACK_SECONDS if started_at else None
    ours: set[int] = set()
    for member in members:
        if root_live and member == root_pid:
            ours.add(member)
            continue
        if root_live and pid_is_descendant(member, root_pid):
            ours.add(member)
            continue
        if lower is not None and upper is not None:
            born = member_wall_start(member)
            if born is not None and lower <= born <= upper:
                ours.add(member)
    return members, [m for m in members if m not in ours], complete


def scope_stop_authorized_for(
    unit: str,
    *,
    started_at: Optional[float] = None,
    exited_at: Optional[float] = None,
    session_exited: bool = True,
    root_pid: Optional[int] = None,
    root_start: Optional[int] = None,
) -> bool:
    """The single blanket-stop gate, shared by the kill path and checkpoint recovery
    (t_52020f03: recovery must not bypass what ``_stop_scope`` enforces).

    Allows only with FULL sight: at least one member provably ours (mixed scopes
    keep #70716 double-fork reaping) or the scope CONFIRMED empty. Refuses when
    every member is unprovable, and — round 3, greptile thread 4995319963 —
    whenever the membership read was incomplete even if a visible member is
    provably ours: the SIGKILL acts on the whole cgroup, and what the walk could
    not read it cannot rule out. Unknown members are unprovable members."""
    members, foreign, complete = scope_foreign_members(
        unit, started_at=started_at, exited_at=exited_at, session_exited=session_exited,
        root_pid=root_pid, root_start=root_start)
    if complete and ((not members) or len(foreign) < len(members)):
        return True  # confirmed empty, or at least one member provably ours (#70716)
    if not complete and members and len(foreign) < len(members):
        why = (f"membership could not be fully read (unreadable or truncated cgroup walk): of "
               f"the {len(members)} visible member(s) ({_pid_list_shape(members)}) "
               f"{len(members) - len(foreign)} is/are provably ours, but the unseen remainder "
               "of the cgroup may hide strangers")
    elif members:
        why = (f"none of its {len(members)} member(s) ({_pid_list_shape(foreign)}) can be proven "
               "to descend from this session")
    else:
        why = ("membership could not be fully read (unreadable or truncated cgroup walk): "
               "unknown members are unprovable members")
    logger.warning(
        "refusing blanket stop of systemd scope %s: %s (root pid %s, window %s..%s); "
        "leaving the scope running for the scope reaper",
        unit, why, root_pid, started_at or "?", exited_at or "?")
    return False


def scope_stop_authorized(session) -> bool:
    """Whether a blanket stop of ``session``'s systemd scope is targeted enough to run.

    Returns False — leaving the scope running — when the scope holds members but
    NONE is provably a descendant of this session (foreign orphans that joined the
    same scope after the fact; the t_e2ff1836 collateral-kill class), or when the
    scope's membership cannot be fully read (t_52020f03). The refusal names the
    scope and its members at WARNING so the operator sees exactly who was protected;
    the gateway scope reaper stays the janitor for such scopes, killing them under
    its own dead-owner + grace policy."""
    unit = getattr(session, "systemd_unit", "") or ""
    if not unit:
        return True
    return scope_stop_authorized_for(
        unit,
        started_at=getattr(session, "started_at", 0.0) or None,
        exited_at=getattr(session, "exited_at", 0.0) or None,
        session_exited=bool(getattr(session, "exited", True)),
        root_pid=getattr(session, "pid", None),
        root_start=getattr(session, "host_start_time", None),
    )
