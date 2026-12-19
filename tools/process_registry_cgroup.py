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
        from hermes_cli.config import DEFAULT_CONFIG, cfg_get, read_raw_config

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
        from hermes_cli.config import cfg_get, read_raw_config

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
        from hermes_cli.config import cfg_get, read_raw_config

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
    from tools.process_registry import _is_supervised_gateway_process

    if _is_supervised_gateway_process():
        return True
    if os.environ.get("_HERMES_GATEWAY") != "1":
        return False
    try:
        from gateway.restart import is_supervised_gateway_launch
        from gateway.status import get_running_pid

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
    import shutil
    import subprocess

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


def _stop_systemd_unit(unit_name: str) -> bool:
    """Stop a transient systemd user scope by unit name.
    Reaps the *entire* cgroup — catching double-forked descendants reparented to init
    inside the scope that survive a plain PID signal (SIGTERM all, SIGKILL after
    ``TimeoutStopSec``). True if stopped or already gone; False if ``systemctl`` is
    unavailable or the stop failed.

    See #70716. Lives here (the scope/cgroup module) because ``tools/process_registry.py``
    is at its FILE_LINES cap; re-exported from there for existing importers.
    """
    import shutil
    import subprocess

    from tools.process_registry import systemd_user_bus_env

    binary = shutil.which("systemctl")
    if binary is None:
        return False
    try:
        result = subprocess.run(
            [binary, "--user", "stop", unit_name],
            capture_output=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
            env=systemd_user_bus_env(),
            check=False,
        )
        if result.returncode != 0:
            stderr = (result.stderr or b"").decode(errors="replace").strip()
            if any(marker in stderr.lower() for marker in ("not loaded", "not found", "does not exist")):
                return True
            logger.debug("systemctl --user stop %s exited %d: %s", unit_name, result.returncode, stderr)
            return False
        return True
    except Exception as exc:
        logger.debug("systemctl --user stop %s failed: %s", unit_name, exc)
        return False
