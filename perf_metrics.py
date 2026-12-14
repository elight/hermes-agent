"""Always-on bounded perf metrics for the node textfile collector (ADR-293, Decision 7).

The knob-gated raw log (``perf_telemetry.py``) answers "what exactly happened" inside a
manual window; this module answers "how much, how fast, how often" OUTSIDE any window.
Evan's ruling 2026-12-09: correlation against the other hermes_* series on
192.168.1.37:9090 is worthless if the metric exists only while the knob is on, so NO
``HERMES_PERF_TELEMETRY`` check guards any increment here. The accepted cost is one
bucket increment per exchange — the same order as the always-on ``tui_gateway.rpc_metrics``
accounting (the ADR's named cost baseline; escalate above it, never silently re-gate).

The two artefacts stay two products ON PURPOSE: the raw log carries ``conn`` (per-caller
attribution); the metrics deliberately have NO conn/session label. Cardinality is the
contract — labels are exactly ``proto``/``surface``/``op``/``status_class``/``proc``,
buckets are fixed at 1 ms..300 s (never deployment-configurable; ceiling raised from
30 s by the 2026-12-13 ADR-293 amendment), and above ``_OP_CAP``
distinct ops the tail folds into ``op="unmatched"`` (top ops kept by count) with ONE
WARN. Sustained "unmatched" traffic means op normalization failed — fix normalization,
never the cap. Production ``proc`` has 2 values and doubles the worst-case series count
(validation lanes add one operator-named value per explicit ``HERMES_PERF_PROC`` spawn;
see ``_PROC_NAME_RE``; ADR-293's label contract carries ``proc`` since 2026-12-11,
t_e6042319).

Transport: the existing textfile pipeline (the one already carrying ``hermes_gateway_cgroup_*``
from the Hermes VM to Prometheus via node_exporter's ``--collector.textfile.directory``,
llmbox ``services/hermes-vm/``). Only the two monitored daemons write: ``process_identity``
maps the argv subcommand (``gateway run`` -> ``gateway``, ``dashboard`` -> ``serve``) and
EVERY other process — kanban worker, TUI, one-shot CLI — never writes a collector file.
``HERMES_PERF_PROC`` RENUMBERS the lane, it never opens one: a review/deploy validation
spawn sets it to ``gateway-validation`` so its series separate from production's (t_1bc34b75
caught validation processes squatting the production gateway's series). Each writer owns one
INSTANCE slot ``hermes-perf-<proc>.<pid>.<boot_id>.prom`` — the pid+boot stamps make two
processes physically unable to share a file (t_30e37ab3, the slot-name-collision fix), and
they let the boot sweep prove a leftover file's writer dead (pid gone or another boot)
without ever touching a live holder's file. Normal exit unlinks exactly its own slot.

ONE FILE PER COLLECTOR DIRECTORY IS A HARD PRECONDITION: two files carrying the same
metric-name+label-values pair make client_golang's registry fail the WHOLE textfile
gather (the memory-cage alert family dies with it). With per-instance files the
guarantee is ELECTIONS, not name uniqueness: a writer must win the per-lane exclusive
``flock`` ``.hermes-perf-<proc>.lock`` (the same sidecar name t_e6042319 introduced, so
old-code and new-code writers still exclude each other across the upgrade) before
writing, and holds it for the process lifetime — exactly ONE live writer per ``proc``
value at any instant, so no pair can repeat across the live files. A process that
loses the election never writes (its registry simply stays unexported — the accepted
t_e6042319 trade); that is why validation spawns carry their OWN lane via
``HERMES_PERF_PROC`` instead of queueing behind production. The kernel releases the
flock if the holder dies; the boot sweep then removes the dead generation's slot and
any orphan sidecar (flock-staleness precedent: hermes_cli/plugins_state.py).

Stdlib only (same doctrine as the cgroup exporter: the instrument must not die because
a venv is mid-rebuild). Every public entry point swallows its own errors — accounting
must never fail the reply it measures (rpc_metrics doctrine); failures are counted and
exported, never silent.
"""

from __future__ import annotations

import atexit
import bisect
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path

try:  # POSIX-only; a Windows box has no textfile pipeline here, degrade to direct writes
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger("perf_metrics")

# Fixed buckets 1 ms..300 s (ADR-293 Decision 7, ceiling 30 s -> 300 s by the
# 2026-12-13 amendment, card t_dae96861). NOT deployment-configurable.
BUCKETS_S = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30,
             60, 120, 300)
# Frames are a COUNT, so the seconds ladder would be nonsense; same geometric shape,
# counted. ``_sum`` of this family is the total frames delivered — the batch-size signal.
BUCKETS_FRAMES = (1, 2, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000)

# Cardinality cap on distinct ``op`` values (the fold tail lives under UNMATCHED, which
# does not occupy a slot). 500 ops x a handful of label combinations is already ~10^4
# series — the ceiling is a hair trigger; hitting it is itself the finding. The ``proc``
# label (2 values, one per monitored daemon) DOUBLES the worst case to ~2x10^4 series;
# documented per the t_e6042319 label-contract amendment, cap stays 500.
_OP_CAP = 500
UNMATCHED = "unmatched"

# Rewrite cadence inside the ADR's 15-30 s band. Deliberately not an env knob: the card
# fixes the band; a knob is how a "15-30 s" contract drifts to "whenever".
_INTERVAL_S = 20.0

# $HOME, not HERMES_HOME: this is exactly where the node_exporter textfile directory
# lives on the monitored host (llmbox services/install-hermes-gateway-cgroup-metrics.sh).
# The BASE name — the writer exports per-instance slots derived from it (see out_path).
_OUT_DEFAULT = "~/.hermes/metrics/hermes-perf.prom"

# Slot/lane name grammar (t_30e37ab3). A slot name stamps the writer's identity for
# post-mortem cleanup: hermes-perf-<proc>.<pid>.<boot-id>.prom. ``proc`` accepts the
# same charset as a validation lane name; the pid/boot stamps are what the boot sweep
# probes. A name that does NOT parse is a pre-instance-generation file (legacy shared
# or #341 per-type) — cleaned by the election-flock rule, exactly as before.
_PROC_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
_BOOT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
_SLOT_NAME_RE = re.compile(
    r"hermes-perf-(?P<proc>[A-Za-z][A-Za-z0-9_-]{0,31})"
    r"\.(?P<pid>[1-9][0-9]{0,7})\.(?P<boot>[A-Za-z0-9][A-Za-z0-9-]{0,63})\.prom")


# ── process identity (which textfile belongs to this process) ────────────────

# The monitored host runs exactly two long-lived Hermes daemons, each a systemd user
# unit; both ExecStarts carry the subcommand as the FIRST argv token after the program
# (measured live 2026-12-11 from /proc/<MainPID>/cmdline of both units — the hermes
# launcher runs ``python -I -c <bootstrap> <subcommand> ...``, so argv[1] IS the
# subcommand):
#   hermes-gateway.service:  ... gateway run
#   hermes-serve.service:    ... dashboard --skip-build --no-open --host 0.0.0.0 --port 9119
# The serve unit runs the DASHBOARD subcommand; its proc value stays ``serve`` because
# monitoring names the unit, not the subcommand (the naming trap is pinned by test).
def process_identity(argv: list[str] | None = None) -> str | None:
    """Writer identity for this process: ``gateway`` | ``serve`` | ``None`` (never write).

    Derived ONLY from the argv subcommand token (t_e6042319 PE decision A) — never from
    an env knob (HX002) or config: the unit manager's ExecStart already declares the
    identity. A process that is not one of the two monitored daemons (kanban worker,
    TUI, one-shot CLI) gets ``None`` and NEVER touches the collector directory; that
    also closes the latent hijack where any short-lived Hermes process could win the
    old global directory lock and export an empty registry. ``gateway`` requires its
    ``run`` token — ``hermes restart gateway`` NAMES the gateway without BEING it.
    """
    args = list(sys.argv if argv is None else argv)[1:]
    if args and args[0] == "dashboard":  # the hermes-serve unit's subcommand
        return "serve"
    if args[:2] == ["gateway", "run"]:
        return "gateway"
    return None


_PROC: str | None = None      # cached identity (argv is frozen for the process lifetime)
_proc_resolved = False
_override_warned = False
_BOOT_ID: str | None = None   # cached kernel boot id (frozen: it cannot change mid-process)


def _proc_override(base: str | None) -> str | None:
    """Apply ``HERMES_PERF_PROC`` to the argv-derived identity.

    The knob RENAMES a writer lane, it never opens one: a non-daemon (``base is None``)
    stays a non-writer no matter what the env says, and an invalid value falls back to
    the argv identity with ONE WARN. Validation spawns set ``gateway-validation`` so
    their series can never be mistaken for the production gateway's (t_1bc34b75).
    """
    global _override_warned
    if base is None:
        return None
    # Card t_30e37ab3: per-PROCESS metrics-lane identity set by the spawner before exec;
    # config.yaml is per-deployment and cannot separate a validation spawn from the
    # production gateway. Rename-only (never enables a writer), charset-validated.
    raw = os.environ.get("HERMES_PERF_PROC", "").strip()  # health: allow HX002 -- metrics-lane handoff, sibling precedent HERMES_GUARD_* boot identity handoffs; not a user-facing setting
    if not raw:
        return base
    if _PROC_NAME_RE.fullmatch(raw):
        return raw
    if not _override_warned:
        _override_warned = True
        logger.warning("HERMES_PERF_PROC=%r rejected (use [%s]); keeping identity %r",
                       raw, _PROC_NAME_RE.pattern, base)
    return base


def _boot_id() -> str:
    """The kernel's id for the running boot (Linux), cached; ``"0"`` where unreadable.

    Same source as ``hermes_cli.process_identity._live_boot_id`` (re-implemented
    instead of imported: this module is stdlib-only by doctrine). A non-Linux box
    has no textfile pipeline here anyway (the sweep that consumes this needs flock).
    """
    global _BOOT_ID
    if _BOOT_ID is None:
        try:
            text = Path("/proc/sys/kernel/random/boot_id").read_text(
                encoding="utf-8-sig").strip()  # windows-footgun: ok — utf-8-sig also reads plain ASCII
        except OSError:
            text = ""
        _BOOT_ID = text if _BOOT_ID_RE.fullmatch(text) else "0"
    return _BOOT_ID


def resolve_identity() -> str | None:
    """Cached :func:`process_identity` for this process, with the lane override applied."""
    global _PROC, _proc_resolved
    if not _proc_resolved:
        _PROC = _proc_override(process_identity())
        _proc_resolved = True
    return _PROC

_LOCK = threading.Lock()
_START_LOCK = threading.Lock()

# Each series row is [count, sum, b0, b1, ...] with per-bucket (NON-cumulative) counts;
# render() emits the cumulative form the Prometheus text format requires.
_REQUEST: dict[tuple, list] = {}
_STREAM_TTFB: dict[tuple, list] = {}
_STREAM_TOTAL: dict[tuple, list] = {}
_STREAM_FRAMES: dict[tuple, list] = {}
_EVENTS: dict[tuple, int] = {}
# op -> total observations across every family (excludes UNMATCHED); the eviction
# ranking for the fold. Kept alongside the families under the one lock.
_OP_TOTALS: dict[str, int] = {}

_FAILED = 0        # observe() calls that hit the safety net
_FOLDED_OPS = 0    # ops evicted into UNMATCHED (the "fix normalization" signal)
_WRITE_FAILED = 0  # textfile write attempts that failed (series then age — visible via last_write)
_fold_warned = False
_writer_started = False
# Retirement latch for the writer loop. reset() raises it so a thread started under a
# test cannot outlive its teardown (it would loop at production cadence against the real
# collector dir); start_writer() drops it before spawning, so a fresh writer never sees a
# stale stop. Production never calls reset(): exactly one writer per process, forever.
_writer_stopped = False
_lock_handle = None    # this writer's LANE election flock handle, held for the process lifetime
_own_textfile = None   # the slot this process actually wrote (exit-cleanup target)
_atexit_registered = False


def status_class(status) -> str:
    """Raw status -> the bounded ``status_class`` label (``ok`` | ``error``).

    Numeric < 500 is ok (4xx is client-caused; the server completed the exchange),
    numeric >= 500 is error; any non-numeric value is error EXCEPT the literal ``ok``
    (this maps relay ``timeout``/``failure`` and RPC ``error`` strings in one rule).
    ``None`` (no failure signal at all) reads ok — absence of a failure signal is not
    a failure. Raw codes live in the raw log only.
    """
    if status is None:
        return "ok"
    try:
        return "ok" if int(str(status)) < 500 else "error"
    except (TypeError, ValueError):
        return "ok" if str(status).strip().lower() == "ok" else "error"


# ── increments (all never raise; counted on failure) ─────────────────────────


def observe(*, kind: str, proto: str, surface: str, op: str, ms=None, status=None,
            ttfb_ms=None, frames=None) -> None:
    """One dispatch from ``perf_telemetry.emit`` — the shared completion choke point.

    kind=request|error -> the request-duration histogram (when a duration exists);
    kind=stream -> the three stream families, ONE observation per aggregate (Decision 2);
    kind=event-count -> the events counter. Unknown kinds are ignored (never a new series).
    """
    global _FAILED
    try:
        sc = status_class(status)
        if kind in ("request", "error"):
            if ms is not None:
                with _LOCK:
                    _bump_locked(_REQUEST, (proto, surface, op, sc), BUCKETS_S, op,
                                 max(0.0, float(ms) / 1000.0))
        elif kind == "stream":
            with _LOCK:
                key = (proto, surface, op, sc)
                if ms is not None:
                    _bump_locked(_STREAM_TOTAL, key, BUCKETS_S, op,
                                 max(0.0, float(ms) / 1000.0))
                if ttfb_ms is not None:
                    _bump_locked(_STREAM_TTFB, key, BUCKETS_S, op,
                                 max(0.0, float(ttfb_ms) / 1000.0))
                if frames is not None:
                    _bump_locked(_STREAM_FRAMES, key, BUCKETS_FRAMES, op, float(frames))
        elif kind == "event-count":
            with _LOCK:
                _admit_op_locked(op)
                key = (proto, surface, op)
                _EVENTS[key] = _EVENTS.get(key, 0) + 1
                if op != UNMATCHED:
                    _OP_TOTALS[op] = _OP_TOTALS.get(op, 0) + 1
        else:
            return
        if not _writer_started:
            start_writer()
    except Exception:  # health: allow BLE001 -- last-resort boundary (rpc_metrics doctrine): accounting must never fail the reply it measures
        _FAILED += 1


def _bump_locked(table: dict, key: tuple, buckets: tuple, op: str, value: float) -> None:
    """Histogram bump, LOCK HELD. Admits ``op`` first (the fold may rewrite keys).

    ``_OP_TOTALS`` counts BUMPS per op (a stream aggregate bumps up to three families,
    so it ranks by bump volume, not exchanges — good enough for eviction ranking and
    for the "fix normalization" signal). UNMATCHED is deliberately outside the ranking:
    it never occupies a cap slot and is never a fold victim.
    """
    _admit_op_locked(op)
    row = table.get(key)
    if row is None:
        row = table[key] = [0, 0.0] + [0] * len(buckets)
    row[0] += 1
    row[1] += value
    idx = bisect.bisect_left(buckets, value)  # le=boundary is inclusive: 0.001 lands in le=0.001
    if idx < len(buckets):
        row[2 + idx] += 1
    if op != UNMATCHED:
        _OP_TOTALS[op] = _OP_TOTALS.get(op, 0) + 1


def _admit_op_locked(op: str) -> None:
    """LOCK HELD. Above ``_OP_CAP`` distinct ops, evict the lowest-count op into the
    ``unmatched`` fold until there is room for a newcomer. One WARN per process."""
    global _fold_warned, _FOLDED_OPS
    if op == UNMATCHED or op in _OP_TOTALS or len(_OP_TOTALS) < _OP_CAP:
        return
    if not _fold_warned:
        _fold_warned = True
        logger.warning("perf metrics: %d distinct ops (cap %d) — folding the lowest-count "
                       "tail into op=%r; sustained unmatched traffic means op normalization "
                       "failed, fix normalization rather than raising the cap",
                       len(_OP_TOTALS), _OP_CAP, UNMATCHED)
    while len(_OP_TOTALS) >= _OP_CAP:
        victim = min(_OP_TOTALS, key=_OP_TOTALS.get)  # keep the TOP ops by count
        _fold_op_into_unmatched_locked(victim)


def _fold_op_into_unmatched_locked(victim: str) -> None:
    """LOCK HELD. Merge every series of ``victim`` into the same-shape ``unmatched``
    series, so all totals stay conserved (sum over series == exchanges observed)."""
    global _FOLDED_OPS
    _OP_TOTALS.pop(victim, None)
    _FOLDED_OPS += 1
    for table in (_REQUEST, _STREAM_TTFB, _STREAM_TOTAL, _STREAM_FRAMES):
        for key in [k for k in table if k[2] == victim]:
            fold_key = key[:2] + (UNMATCHED,) + key[3:]
            src = table.pop(key)
            dst = table.get(fold_key)
            if dst is None:
                table[fold_key] = src
            else:
                for i in range(len(dst)):
                    dst[i] += src[i]
    for key in [k for k in _EVENTS if k[2] == victim]:
        fold_key = key[:2] + (UNMATCHED,)
        _EVENTS[fold_key] = _EVENTS.get(fold_key, 0) + _EVENTS.pop(key)


# ── exposition ───────────────────────────────────────────────────────────────


def _esc(value: str) -> str:
    """Prometheus label-value escaping (op can carry attacker-controlled method names)."""
    text = str(value)
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt(value) -> str:
    if isinstance(value, float):
        return repr(value)  # shortest round-trip; valid Prometheus float syntax
    return str(value)


def _hist_lines(out: list, family: str, help_text: str, table: dict, buckets: tuple,
                proc: str) -> None:
    out.append(f"# HELP {family} {help_text}")
    out.append(f"# TYPE {family} histogram")
    for key in sorted(table):
        row = table[key]
        labels = dict(zip(("proto", "surface", "op", "status_class", "proc"),
                          key + (proc,)))
        base = ",".join(f'{name}="{_esc(value)}"' for name, value in labels.items())
        cumulative = 0
        for i, bound in enumerate(buckets):
            cumulative += row[2 + i]
            if not cumulative:
                continue  # a never-used low bucket adds no information; +Inf pins the total
            out.append(f"{family}_bucket{{{base},le=\"{_fmt(bound)}\"}} {cumulative}")
        out.append(f"{family}_bucket{{{base},le=\"+Inf\"}} {row[0]}")
        out.append(f"{family}_sum{{{base}}} {_fmt(row[1])}")
        out.append(f"{family}_count{{{base}}} {row[0]}")


def render() -> str:
    """The whole registry as Prometheus text format (liveness/failure families last).

    EVERY ``hermes_perf_*`` series carries the ``proc`` label (t_e6042319: two daemons
    share the collector directory; ``proc`` is what makes each metric+labels pair unique
    across files — the client_golang one-file precondition holds by construction). A
    monitored daemon renders ``proc="gateway"``/``proc="serve"``; render() outside one
    (tests, diagnostics) renders ``proc="none"``, which never reaches a scraped file
    because :func:`start_writer` refuses to spawn a writer there.
    """
    proc = resolve_identity() or "none"
    proc_label = f'{{proc="{_esc(proc)}"}}'
    with _LOCK:
        out: list[str] = []
        _hist_lines(out, "hermes_perf_request_duration_seconds",
                    "ADR-293 round-trip latency per exchange (kind=request/error). Labels are "
                    "the complete cardinality budget: NO conn/session label — per-caller "
                    "attribution lives in the raw perf log only.", _REQUEST, BUCKETS_S, proc)
        _hist_lines(out, "hermes_perf_stream_ttfb_seconds",
                    "ADR-293 time-to-first-byte per stream aggregate (one observation per "
                    "stream, never per frame).", _STREAM_TTFB, BUCKETS_S, proc)
        _hist_lines(out, "hermes_perf_stream_total_seconds",
                    "ADR-293 total duration per stream aggregate (one observation per stream).",
                    _STREAM_TOTAL, BUCKETS_S, proc)
        _hist_lines(out, "hermes_perf_stream_frames",
                    "ADR-293 frames per stream aggregate; _sum is the total frames delivered "
                    "(the batch-size signal). Bucket ladder is a frame COUNT, not seconds.",
                    _STREAM_FRAMES, BUCKETS_FRAMES, proc)
        out.append("# HELP hermes_perf_events_total ADR-293 event-count-kind exchanges "
                   "(notifications, SSE push lanes): counted, never timed.")
        out.append("# TYPE hermes_perf_events_total counter")
        for key in sorted(_EVENTS):
            base = ",".join(f'{name}="{_esc(value)}"'
                            for name, value in zip(("proto", "surface", "op", "proc"),
                                                   key + (proc,)))
            out.append(f"hermes_perf_events_total{{{base}}} {_EVENTS[key]}")
        out.append("# HELP hermes_perf_metrics_last_write_timestamp_seconds Unix time of "
                   "this process's last textfile write. Going STALE means the writer died — "
                   "a different failure than 'flat traffic' (hermes_gateway_cgroup_metrics_"
                   "last_write_timestamp_seconds precedent).")
        out.append("# TYPE hermes_perf_metrics_last_write_timestamp_seconds gauge")
        out.append(f"hermes_perf_metrics_last_write_timestamp_seconds{proc_label} "
                   f"{time.time():.3f}")
        out.append("# HELP hermes_perf_metrics_op_folds_total Distinct ops folded into "
                   "op=\"unmatched\" by the cardinality cap. Any sustained rise means op "
                   "normalization failed; fix normalization, never the cap.")
        out.append("# TYPE hermes_perf_metrics_op_folds_total counter")
        out.append(f"hermes_perf_metrics_op_folds_total{proc_label} {_FOLDED_OPS}")
        out.append("# HELP hermes_perf_metrics_failures_total observe()/write attempts "
                   "swallowed by the last-resort boundary (counted, never silent).")
        out.append("# TYPE hermes_perf_metrics_failures_total counter")
        out.append(f"hermes_perf_metrics_failures_total{proc_label} {_FAILED + _WRITE_FAILED}")
        return "\n".join(out) + "\n"


# ── textfile transport ───────────────────────────────────────────────────────


def out_path() -> Path:
    """The per-INSTANCE slot for THIS process: ``hermes-perf-<proc>.<pid>.<boot>.prom``.

    The path itself stays deliberately NOT env-overridable (HX002: no new knobs on an
    always-on card) — ``HERMES_PERF_PROC`` renames the lane only. Tests retarget by
    monkeypatching ``_OUT_DEFAULT`` or passing ``path=`` to :func:`write_textfile`.
    The pid+boot stamps make a slot name unique for the lifetime of the machine's
    current boot (pids do not repeat within a boot), so a writer's file can never be
    a file another process also claims — the t_1bc34b75 collision, structurally gone.
    A process with no writer identity gets the ``none`` name — unreachable through
    the writer thread (:func:`start_writer` refuses), but render()/write_textfile()
    stay callable from tests and diagnostics.
    """
    base = Path(os.path.expanduser(_OUT_DEFAULT))
    proc = resolve_identity()
    if proc is None:
        return base.with_name(f"{base.stem}-none{base.suffix}")
    return base.with_name(f"{base.stem}-{proc}.{os.getpid()}.{_boot_id()}{base.suffix}")


def _cleanup_own_textfile() -> None:
    """atexit: remove exactly the slot THIS process wrote, and nothing else.

    Only the default-target writer registers this (explicit ``path=`` writes are
    diagnostics and stay where they are). The unlink targets OUR instance name, so
    there is no live holder to collide with; crash/SIGTERM paths never run atexit —
    the boot sweep is the backstop for those, same as before.
    """
    global _own_textfile
    path, _own_textfile = _own_textfile, None  # idempotent: whoever holds it unlinks once
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass  # a cleanup must never turn a clean exit into a crash


def write_textfile(path: Path | None = None) -> bool:
    """Render + atomic tmp+rename into the collector directory. Returns success.

    The tmp name ends in ``.tmp`` (node_exporter ignores ``*.prom.tmp``), and lives in
    the same directory so ``os.replace`` is atomic on the same filesystem. A
    default-target write (the writer's own slot, never a diagnostic ``path=``)
    registers the atexit cleanup exactly once.
    """
    global _WRITE_FAILED, _own_textfile, _atexit_registered
    target = Path(path) if path is not None else out_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        text = render()
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        tmp.write_text(text, encoding="utf-8")  # windows-footgun: ok — Prometheus text format is strict UTF-8 without BOM
        os.replace(tmp, target)
        if path is None:
            _own_textfile = target
            if not _atexit_registered:
                atexit.register(_cleanup_own_textfile)
                _atexit_registered = True
        return True
    except OSError:
        _WRITE_FAILED += 1  # the series age visibly: last_write_timestamp goes stale
        return False


def _writer_lock_path(data: Path) -> Path:
    """The stable flock anchor for a data file: ``.<stem>.lock`` beside it.

    The data file ITSELF can carry no useful flock — every tick replaces it via
    ``os.replace`` (new inode, old fd locks a zombie). The sidecar never rotates,
    is hidden (dot-prefixed) and is not ``*.prom``, so node_exporter ignores it.
    For a per-instance slot the sidecar is per-instance (never contended, swept
    with its file); for the legacy/#341 per-type names it is the lane election
    lock; the legacy shared file maps to ``.hermes-perf.lock`` by the same rule.
    """
    return data.parent / f".{data.stem}.lock"


def _proc_lock_path(proc: str) -> Path:
    """The LANE election sidecar: ``.hermes-perf-<proc>.lock``.

    Deliberately the same path #341's per-type writer lock used: the lock's job is
    "one live writer per ``proc`` value", which is exactly what keeps metric+label
    pairs unique across files (the client_golang whole-directory precondition) now
    that the data files themselves are per-instance. An old-code writer holds this
    same flock, so an old/new overlap window is still one-writer, not a doubled dir.
    """
    base = Path(os.path.expanduser(_OUT_DEFAULT))
    return base.parent / f".{base.stem}-{proc}.lock"


def _acquire_writer_lock(target: Path | None = None) -> bool:
    """Once per process: win the ELECTION for this lane (proc value). Sole winner writes.

    Replaces the retired global ``.hermes-perf.lock`` (t_e6042319) and the per-type
    file lock (t_30e37ab3): the loser never writes and never blacked out anyone —
    its registry simply stays unexported while a live holder owns the lane, which is
    why validation spawns carry their own lane via ``HERMES_PERF_PROC``. flock is
    held on the open handle for the process lifetime (released by the kernel on
    death, so a crashed holder never wedges the lane). Without fcntl (Windows)
    there is no central pipeline here — write directly.
    """
    global _lock_handle
    if _lock_handle is not None:
        return True
    if fcntl is None:
        _lock_handle = "noop"
        return True
    proc = resolve_identity()
    if proc is None:
        return False  # laneless (not a monitored daemon): nothing to elect into
    handle = None
    try:
        directory = (target if target is not None else out_path()).parent
        directory.mkdir(parents=True, exist_ok=True)
        handle = open(_proc_lock_path(proc), "a+b")  # held for the process lifetime
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_handle = handle
        return True
    except OSError:
        if handle is not None:
            handle.close()
        return False


def _slot_writer_dead(match: re.Match) -> bool:
    """Prove the writer of a stamped slot dead: its boot is gone or its pid is gone.

    A boot mismatch ALONE is proof: pids restart every boot, so a live pid with an
    old-boot stamp is a different process, not the writer. Within the current boot,
    ``os.kill`` proves death (``ProcessLookupError``); a live pid keeps its slot —
    even when its flock looks free (an unreaped zombie still answers ``kill(0)``:
    conservative, the next sweep re-checks). An inconclusive probe never deletes.
    """
    if match["boot"] != _boot_id():
        return True
    try:
        os.kill(int(match["pid"]), 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False  # PermissionError (another uid, alive) or anything odd: hands off
    return False


def _sweep_orphan_sidecars(directory: Path) -> int:
    """Delete lock sidecars whose data file is gone AND whose flock is free.

    Covers per-instance sidecars the sweep probes created, dead generations' lane
    locks, and the legacy global ``.hermes-perf.lock`` (a still-running pre-#341
    holder keeps flock held -> skipped). Not counted in the sweep's return value:
    that number is the data files removed, pinned by tests.
    """
    removed = 0
    try:
        candidates = sorted(directory.glob(".hermes-perf*.lock"))
    except OSError:
        return 0
    for sidecar in candidates:
        data = directory / f"{sidecar.name[1:].removesuffix('.lock')}.prom"
        if data.exists():
            continue  # paired with a data file: handled by the data sweep
        handle = None
        try:
            handle = open(sidecar, "a+b")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if handle is not None:
                handle.close()
            continue  # live lane holder (or probe race): leave the lock alone
        try:
            sidecar.unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
        finally:
            if handle is not None:
                handle.close()
    return removed


def _sweep_stale_files() -> int:
    """Boot sweep: remove slots whose writer is provably dead; never touch a live one.

    node_exporter serves the directory, so a crashed writer's last file would
    otherwise be exported forever as if live. Two generations of names, two rules:
    a STAMPED slot (``<proc>.<pid>.<boot>.prom``) goes only when pid/boot prove the
    writer dead; an un-stamped legacy/#341 name goes when its flock (the lane
    election lock) is free — a still-running old-code writer holds it. A stamped
    slot additionally requires its own sidecar flock to be free, belt-and-braces.
    Returns the number of data files removed (sidecar cleanup runs after, uncounted).
    """
    directory = out_path().parent
    if fcntl is None:
        return 0  # no flock, no liveness probe: leave every file alone
    removed = 0
    try:
        candidates = sorted(directory.glob("hermes-perf*.prom"))
    except OSError:
        return 0
    for stale in candidates:
        handle = None
        try:
            handle = open(_writer_lock_path(stale), "a+b")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if handle is not None:
                handle.close()
            continue  # a live writer holds this file's lock
        match = _SLOT_NAME_RE.fullmatch(stale.name)
        keep_live = match is not None and not _slot_writer_dead(match)
        try:
            if keep_live:
                continue  # writer alive in this boot: never a live holder's file
            stale.unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass  # vanished mid-sweep: fine, the next boot re-checks
        finally:
            if handle is not None:
                handle.close()  # release; the owner below can take it normally
    _sweep_orphan_sidecars(directory)
    return removed


def _writer_loop() -> None:
    """The daemon tick: sweep once at boot, then rewrite our file every interval."""
    global _WRITE_FAILED
    try:
        _sweep_stale_files()  # best-effort: a failed sweep must not kill the writer
    except Exception:  # health: allow BLE001 -- the write loop below is the real contract
        _WRITE_FAILED += 1
    while not _writer_stopped:
        time.sleep(_INTERVAL_S)
        if _writer_stopped:
            break  # retire between ticks: never write after a reset() tore the test down
        try:
            if _acquire_writer_lock():
                write_textfile()
        except Exception:  # health: allow BLE001 -- a writer thread must never die on one bad tick
            _WRITE_FAILED += 1


def start_writer() -> bool:
    """Start the daemon writer thread on the first observation (idempotent).

    Refuses when this process is NOT one of the two monitored daemons
    (``process_identity()`` -> None, t_e6042319): kanban workers, the TUI and
    one-shot CLIs keep counting in memory but never touch the collector
    directory — under the old global lock any of them could win it and export an
    empty registry. Also refuses under the pytest harness (``PYTEST_CURRENT_TEST``):
    a suite that drives real transports (handle_ws, aiohttp TestServer) must not
    spawn a live writer that writes under the guarded home between assertions.
    The thread itself is pinned explicitly by
    test_writer_thread_starts_on_first_observe, which clears the marker in a fake home.
    """
    global _writer_started, _writer_stopped
    if _writer_started or os.environ.get("PYTEST_CURRENT_TEST"):
        return _writer_started
    if resolve_identity() is None:
        return False  # not gateway, not serve: never a collector writer
    with _START_LOCK:
        if _writer_started:
            return True
        _writer_stopped = False  # a fresh writer must not inherit a stale reset() stop
        # perf_metrics is stdlib-only by doctrine (the instrument must survive a venv
        # rebuild); spawn_context_thread would drag the agent package into the stdio-TUI
        # boot closure, and the writer reads only module globals + the filesystem — there
        # is no ContextVar work to carry. Same reasoning as modeld/daemon.py's daemon.
        # health: allow HX012 -- stdlib-only module, nothing profile-scoped runs on this thread.
        threading.Thread(target=_writer_loop, name="perf-metrics-writer",
                         daemon=True).start()
        _writer_started = True
        return True


def reset() -> None:
    """Drop all state (test/diagnostic seam; production never calls it).

    Also raises the writer stop-latch: a live writer loop retires within one tick, so a
    test that started the real thread cannot leak it past teardown.
    """
    global _FAILED, _FOLDED_OPS, _WRITE_FAILED, _fold_warned, _writer_started
    global _writer_stopped, _lock_handle, _PROC, _proc_resolved, _own_textfile
    global _override_warned
    with _LOCK:
        for table in (_REQUEST, _STREAM_TTFB, _STREAM_TOTAL, _STREAM_FRAMES):
            table.clear()
        _EVENTS.clear()
        _OP_TOTALS.clear()
        _FAILED = _FOLDED_OPS = _WRITE_FAILED = 0
        _fold_warned = False
        _writer_started = False
        _writer_stopped = True
        _PROC = None
        _proc_resolved = False  # a test that swaps sys.argv must re-resolve identity
        _override_warned = False
        _own_textfile = None    # drop the exit-cleanup latch WITHOUT unlinking (test files)
        if _lock_handle not in (None, "noop"):
            _lock_handle.close()
        _lock_handle = None
