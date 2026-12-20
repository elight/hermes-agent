"""SIGKILL any process left in this systemd unit's cgroup.

Runs as ``ExecStopPost=`` after the gateway's main process has exited: the
safety net for long-lived helpers the gateway doesn't track (``adb``, platform
bridges) that would otherwise be orphaned in the cgroup and block
``Restart=always``.  Per-PID SIGKILLs over ``cgroup.procs`` are used instead of
writing ``1`` to ``cgroup.kill``: the kernel has returned ``EINVAL`` on the
cgroup-wide kill while per-PID signal delivery still works.

Kill-first ordering (incident t_0deb97a1 step 4, Dec 6 2026 four-hour outage):
the previous order — import ``gateway.status`` to classify liveness, then kill —
spent the whole ``TimeoutStopSec`` budget stalled on page reclaim inside the very
cgroup it was meant to empty (the heavy import pulls hundreds of modules through
a page cache the kernel is fighting to reclaim), so systemd logged the leftover
process and restarted the unit into the same overloaded cgroup. Four restarts,
same failure. Phase 1 now SIGKILLs from the stdlib alone (``/proc`` +
``/sys/fs/cgroup`` reads, zero project imports); only command lines that COULD
belong to a live gateway runtime are held for a budgeted phase-2 adjudication by
the canonical matcher. Holding is safe: systemd's ``KillMode=mixed`` SIGKILLs
whatever survives at ``TimeoutStopSec`` anyway.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import sys
import threading
from pathlib import Path

#: Wall seconds the phase-2 adjudication may take. It only ever gates the HOLD
#: decision (held processes stay alive when the budget expires), never a kill.
DEFAULT_ADJUDICATION_BUDGET_S = 20.0

#: Command-line tokens/fragments that can belong to a gateway runtime. A cheap
#: OVER-approximation of ``gateway.status.looks_like_gateway_runtime_command_line``
#: (which needs the canonical matcher): a false positive costs one hold plus the
#: budgeted phase-2 verdict; a false negative would SIGKILL a live gateway, so
#: anything remotely runtime-shaped is held.
_SUSPECT_TOKENS = frozenset({
    "gateway.run", "gateway/run.py", "hermes-gateway", "hermes-gateway.exe",
    "desktop-gateway.py", "osascript",
})
_SUSPECT_SUBSTRINGS = (
    "gateway run", "gateway restart", "gateway.run", "gateway/run.py",
    "hermes-gateway", "desktop-gateway",
)

#: Basenames that identify the Hermes CLI entrypoint itself (module spellings
#: are matched on the joined line). Mirrors the canonical matcher's entrypoint
#: gate in ``gateway.status_inline_source._gateway_command_subcommand``.
_HERMES_ENTRYPOINT_BASENAMES = frozenset({"hermes", "hermes.exe"})


def _own_cgroup_path() -> str | None:
    """Return the cgroup v2 path for the calling process, or None."""
    try:
        # surrogateescape: a cgroup path holds filesystem bytes, which need not be UTF-8.
        text = Path("/proc/self/cgroup").read_text(encoding="utf-8-sig", errors="surrogateescape")
    except OSError:
        return None
    match = re.search(r"^0::(.+)$", text, re.MULTILINE)
    return match.group(1).strip() if match else None


def _read_cgroup_pids(cgroup_path: str) -> list[int]:
    try:
        raw = Path(f"/sys/fs/cgroup{cgroup_path}/cgroup.procs").read_text(encoding="utf-8")
    except OSError:
        return []
    pids: list[int] = []
    for line in raw.splitlines():
        with contextlib.suppress(ValueError):
            pids.append(int(line.strip()))
    return pids


def _parent_is_systemd() -> bool:
    """True when this process was spawned by a systemd manager (ExecStopPost etc.).

    Any other parent (an agent terminal tool, a shell) shares a *live*
    process's cgroup, so reaping there would SIGKILL that process. No PID-1
    shortcut: in a container the gateway itself can be PID 1 (or init can be
    ``tini``), so PID 1 must present as systemd too; an unreadable
    ``/proc/<ppid>/comm`` fails closed.
    """
    ppid = os.getppid()
    try:
        return Path(f"/proc/{ppid}/comm").read_text(encoding="utf-8").strip() == "systemd"
    except OSError:
        return False


def _read_cmdline(pid: int) -> str | None:
    """Raw argv of *pid* as one space-joined string; None when unreadable.

    Stdlib ``/proc`` only — deliberately NOT ``gateway.status._read_process_cmdline``:
    its psutil/ps fallbacks are exactly the import weight phase 1 refuses to pay,
    and this module is Linux-only (``/proc``) anyway. An unreadable cmdline means
    already-exited or zombie — precisely what the reaper clears.
    """
    try:
        # windows-footgun: ok — Linux-only (reads /proc; runs from a systemd unit)
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    return raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()


def _maybe_gateway_runtime(cmdline: str) -> bool:
    """Cheap pre-filter: *could* this command line host the live gateway runtime?

    Never consulted to prove a process IS the gateway — only to decide which PIDs
    phase 1 holds for the canonical matcher instead of killing. Deliberately
    over-holds: the real runtime matcher (``gateway.status_inline_source``) needs a
    Hermes entrypoint plus the ``gateway run``/``restart`` subcommand — or a bare
    ``gateway`` token, which it also reads as runtime — or a gateway-dedicated
    entrypoint, and every one of those shapes carries the tokens checked here.
    A memory bomb's command line (``python -c "bytearray(2**33)"``,
    a pytest sweep — repo paths like ``tests/gateway/`` are path components, never
    bare ``gateway`` tokens) is killed without any project import at all.
    """
    lowered = cmdline.lower()
    tokens = lowered.split()
    if any(token in _SUSPECT_TOKENS or token.rsplit("/", 1)[-1] in _SUSPECT_TOKENS
           or token.endswith("/gateway/run.py") for token in tokens):
        return True
    # The Hermes CLI spells the runtime as `… gateway run|restart`; token-set
    # membership, NOT adjacency: `--profile <name>` sits between them.
    if "gateway" in tokens and any(token in ("run", "restart") for token in tokens):
        return True
    # Bare `gateway` verb, no `run`: the canonical matcher reads "bare `gateway`
    # runs" (legacy/hand-written units use `hermes gateway`, `-p`/`--profile`
    # selectors, `--replace` tails). Missing these would SIGKILL a live gateway
    # before adjudication; over-holds (e.g. `hermes gateway status`) cost one
    # phase-2 verdict. The entrypoint basename is quote-stripped and slash-normalized
    # exactly as the canonical matcher does it: a bare split leaves quotes glued to a
    # quoted ExecStart's basename, which would kill the unit it is naming.
    if "gateway" in tokens and (
        any(token.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1]
            in _HERMES_ENTRYPOINT_BASENAMES for token in tokens)
        or "hermes_cli.main" in lowered
        or "hermes_cli/main.py" in lowered
    ):
        return True
    # One-token argv payloads (inline JXA scripts) hide the embedded argv inside.
    return any(fragment in lowered for fragment in _SUSPECT_SUBSTRINGS)


def _adjudication_budget_s() -> float:
    # Stop-path valve, not a product setting: ExecStopPost is stdlib-first by doctrine and
    # cannot read config.yaml (that import chain timed out in incident t_5c732c6d).
    raw = os.environ.get("HERMES_CGROUP_CLEANUP_BUDGET_S", "").strip()  # health: allow HX002 -- stop-path diagnostic valve; config.yaml is unreadable on the stdlib-first ExecStopPost path
    try:
        budget = float(raw) if raw else DEFAULT_ADJUDICATION_BUDGET_S
    except ValueError:
        budget = DEFAULT_ADJUDICATION_BUDGET_S
    return budget if budget > 0 else DEFAULT_ADJUDICATION_BUDGET_S


def _adjudicate_held(held: list[tuple[int, str]], budget_s: float) -> tuple[list[int], list[int]]:
    """Split held ``(pid, cmdline)`` pairs into ``(kill, live)`` on a wall budget.

    The import runs on a daemon thread: under the incident's reclaim stall even
    the LIGHT canonical module (``gateway.status_inline_source``, the matcher's
    real home) can block forever, and the reaper must return inside the unit's
    stop budget. An expired budget holds everything (``live``) — the safe answer,
    since only remotely runtime-shaped command lines were ever held.
    """
    verdict: dict[str, tuple[list[int], list[int]]] = {}

    def _classify() -> None:
        try:
            from gateway.status_inline_source import _gateway_command_subcommand
        except Exception:  # health: allow BLE001 -- a broken dep graph raises anything; without
                           # the matcher the only safe verdict is HOLD, so swallow and hold
            return
        kill: list[int] = []
        live: list[int] = []
        for pid, cmdline in held:
            try:
                subcommand = _gateway_command_subcommand(cmdline)
            except Exception:  # health: allow BLE001 -- a matcher blowup on one command line
                               # must never turn into SIGKILL of a possibly-live gateway
                live.append(pid)
                continue
            (live if subcommand in ("run", "restart") else kill).append(pid)
        verdict["verdict"] = (kill, live)

    worker = threading.Thread(target=_classify, name="cgroup-cleanup-adjudicate", daemon=True)
    worker.start()
    worker.join(budget_s)
    result = verdict.get("verdict")
    if result is None:
        print(f"cgroup_cleanup: gateway-runtime adjudication unavailable within {budget_s:.1f}s — "
              f"leaving {len(held)} held process(es) untouched", file=sys.stderr, flush=True)
        return [], [pid for pid, _ in held]
    return result


def reap_cgroup(cgroup_path: str | None = None, *, adjudication_budget_s: float | None = None) -> tuple[int, bool]:
    """SIGKILL every PID in the cgroup other than the caller. Returns ``(killed, live)``.

    The kill sweep is phase 1 — stdlib only, before any project import — because
    under memory pressure a slow import inside this cgroup never finishes at all
    (see module docstring). Command lines that could belong to a live gateway
    runtime skip the sweep and face the canonical matcher on a budget; if that
    verdict never arrives they stay alive. ``live=True`` therefore reads "a live
    gateway runtime is, or conservatively may be, in the cgroup" — and every
    NON-suspect leftover has already been SIGKILLed by then, which the incident
    demanded and which ``KillMode=mixed`` would do at ``TimeoutStopSec`` anyway.

    Unlike the pre-incident guard, a live gateway no longer shields the other
    leftovers: it only protects itself.
    """
    cgroup_path = _own_cgroup_path() if cgroup_path is None else cgroup_path
    if not cgroup_path:
        return 0, False
    me = os.getpid()
    held: list[tuple[int, str]] = []
    killed = 0
    # One fresh read, classify-and-kill in the same pass: classification is a
    # /proc read taking microseconds, so the PID-reuse window between the read
    # and the signal is far tighter than the old guard-then-reread dance.
    for pid in _read_cgroup_pids(cgroup_path):
        if pid == me:
            continue
        cmdline = _read_cmdline(pid)
        if cmdline is not None and _maybe_gateway_runtime(cmdline):
            held.append((pid, cmdline))
            continue
        try:
            os.kill(pid, signal.SIGKILL)  # windows-footgun: ok — Linux-only (reads /proc, /sys/fs/cgroup; runs from a systemd unit)
            killed += 1
        except (ProcessLookupError, PermissionError):
            continue
    if held:
        kill_held, live = _adjudicate_held(held, _adjudication_budget_s() if adjudication_budget_s is None else adjudication_budget_s)
        for pid in kill_held:
            try:
                os.kill(pid, signal.SIGKILL)  # windows-footgun: ok — Linux-only
                killed += 1
            except (ProcessLookupError, PermissionError):
                continue
    else:
        live = []
    if live:
        print("cgroup_cleanup: a live gateway runtime is still in the cgroup — it was left "
              "untouched; everything else was reaped. Stop the service first (then ExecStopPost "
              "reaps its orphans).", file=sys.stderr, flush=True)
    return killed, bool(live)


def maybe_contain_own_cgroup() -> int:
    """Contain the unit cgroup before a supervised boot when it is already over ``memory.high``.

    A restarted main process can boot into a cgroup its dead predecessor never
    left: leftovers above ``memory.high`` throttle every page the new runtime
    touches (the incident's third restart booted into the second one's mess).
    Called from ``hermes_cli.venv_sync.prepare_launch`` before ANY heavy boot work
    (imports, dependency sync, product build): when the own cgroup is over
    ``memory.high`` AND holds leftover processes, reap them now. Returns the
    number killed (0 = no action taken). Never raises — containment failing must
    not stop a boot that would otherwise succeed.
    """
    try:
        if sys.platform != "linux":
            return 0
        from hermes_cli.memory_pressure import own_cgroup_over_memory_high
        from hermes_cli.venv_sync import _supervised_child

        if not _supervised_child():
            return 0  # A user's shell shares no unit cgroup with a previous generation.
        over = own_cgroup_over_memory_high()
        if over is None:
            return 0
        path = _own_cgroup_path()
        if not path:
            return 0
        me = os.getpid()
        leftovers = [pid for pid in _read_cgroup_pids(path) if pid != me]
        if not leftovers:
            return 0  # Over the line on our own fresh demand, not on leftovers.
        current, high = over
        print(f"hermes: own cgroup at {current // (1 << 20)} MiB is above memory.high "
              f"{high // (1 << 20)} MiB with {len(leftovers)} leftover process(es) from the "
              "previous generation; reaping before boot", file=sys.stderr, flush=True)
        killed, live = reap_cgroup(path)
        print(f"hermes: pre-boot containment reaped {killed} process(es)"
              + ("; a live gateway runtime remains — left untouched" if live else ""),
              file=sys.stderr, flush=True)
        return killed
    except Exception as exc:  # health: allow BLE001 -- optional boot hygiene: we log the reason
                              # below and return; a containment crash must not stop a boot
        print(f"hermes: pre-boot containment skipped ({type(exc).__name__}: {exc})",
              file=sys.stderr, flush=True)
        return 0


def reap_foreground_scopes() -> bool:
    """Stop the foreground scopes of every gateway PID that is no longer alive.

    A foreground ``terminal`` command runs in ``hermes-fg-<gateway pid>-*.scope``
    (see #70716), which neither this unit's ``KillMode=`` nor the cgroup reap above
    reaches: the gateway stops its own scopes from inside the process, so a gateway that
    was SIGKILLed never runs that funnel, and the next gateway has a new PID.

    The units are *enumerated* rather than derived from the gateway's PID record, because
    ``$MAINPID`` is unset in ``ExecStopPost`` (``man systemd.service``; measured on
    systemd 255, including a stop that hit the ``TimeoutStopSec`` escalation) and the
    record is a weaker signal than it looks: a concurrent status read with
    ``cleanup_stale=True`` can unlink a stale record before this hook runs, and a
    ``--replace`` unlink no-ops when the record already names the new process. Each unit's
    own name carries the PID that issued it, so a live gateway keeps its scopes by
    construction and a dead one's are stopped without needing any record at all.

    Returns True when at least one unit was stopped. Best effort by construction: an
    unreachable manager or an unnameable unit means no stop, and enqueuing a stop is
    not proof that the scope is gone before ``Restart=`` starts the next gateway.
    """
    from terminal_backends.local import sweep_dead_foreground_scopes

    return sweep_dead_foreground_scopes() > 0


def main() -> int:
    if not _parent_is_systemd():
        print(
            "cgroup_cleanup: refusing — not spawned by systemd. Running this "
            "inside a live process's cgroup would SIGKILL that process. "
            "Run it via the systemd unit's ExecStopPost, or call "
            "reap_cgroup(cgroup_path) with an explicit stopped-service path.",
            file=sys.stderr,
        )
        return 1
    killed, live = reap_cgroup()
    if live:
        return 1
    # Only after a permitted reap: the refusal above means a live gateway is in
    # this cgroup, and its foreground scopes must not be stopped.
    reap_foreground_scopes()
    if killed:
        print(f"cgroup_cleanup: reaped {killed} leftover process(es) from the unit cgroup",
              file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
