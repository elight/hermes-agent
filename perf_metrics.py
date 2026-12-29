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
never the cap. ``proc`` has 2 values and doubles the worst-case series count (see
``_OP_CAP``; ADR-293's label contract carries ``proc`` since 2026-12-11, t_e6042319).

Transport: the existing textfile pipeline (the one already carrying ``hermes_gateway_cgroup_*``
from the Hermes VM to Prometheus via node_exporter's ``--collector.textfile.directory``,
llmbox ``services/hermes-vm/``). Only the two monitored daemons write: ``process_identity``
reads the kernel's cgroup placement for the two monitored units (the unit manager's own
record — the argv subcommand tail it replaces was a leaky proxy, t_3fe745ab) and EVERY
other process — kanban worker, TUI, one-shot CLI, test-rig unit — never writes a
collector file.
Each daemon's writer thread rewrites its OWN file ``hermes-perf-<proc>.prom`` every
``_INTERVAL_S`` (15-30 s band), atomically (tmp + ``os.replace``). Counters are cumulative;
a reset at process start is contract-acceptable. ``host``/``instance`` come from the node
scrape config, never from this file.

ONE FILE PER COLLECTOR DIRECTORY IS A HARD PRECONDITION: two files carrying the same
metric-name+label-values pair make client_golang's registry fail the WHOLE textfile
gather (the memory-cage alert family dies with it). It holds by CONSTRUCTION: every
series carries ``proc``, so no pair can repeat across the per-daemon files (pinned by
test, not by the flock). The earlier one-shared-file design put the directory behind a
process-lifetime exclusive ``flock``; every holder switch then silently blacked out the
loser's WHOLE registry for hours (incident 2026-12-11, RCA t_e6042319 — five holder
flips in one day made "which Hermes metrics exist in Prometheus" a restart lottery).
Now each writer flocks only its own lock sidecar (one writer per identity; the kernel
releases it if the holder dies) and sweeps the directory at boot for files whose flock
is free — crashed residue and the legacy shared file go, live files never get touched
(flock-staleness precedent: hermes_cli/plugins_state.py).

Stdlib only (same doctrine as the cgroup exporter: the instrument must not die because
a venv is mid-rebuild). Every public entry point swallows its own errors — accounting
must never fail the reply it measures (rpc_metrics doctrine); failures are counted and
exported, never silent.
"""

from __future__ import annotations

import bisect
import logging
import os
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

# Turn-build legs (t_e4c49984) need their OWN ladder: the card's alert is "p95 of any leg > 10 s"
# and the legs it was written about run 30-40 s (cold worker boot 30.5 s, a 39 s compression
# attempt in the same window). On BUCKETS_S those measurements all land in +Inf and the spike
# the page exists to catch is invisible. Same shape as the request ladder, extended to 300 s.
# ``BUCKETS_S`` itself is ADR-293's fixed contract and is NOT touched.
BUCKETS_TURN_LEG_S = (0.02, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60, 120, 300)

# Cap on distinct (profile, model, surface) combinations in the leg family. The leg NAME is a
# closed set (turn_legs.LEGS), so combinations are the only growth axis: 64 combos x 10 legs x
# ~14 buckets is already ~9x10^3 lines worst case. A profile-model-surface triple is a real
# deployment dimension (unlike an op), so the fold is the emergency brake, not a schedule.
_LEG_COMBO_CAP = 64
LEG_COMBO_OTHER = "other"

# Rewrite cadence inside the ADR's 15-30 s band. Deliberately not an env knob: the card
# fixes the band; a knob is how a "15-30 s" contract drifts to "whenever".
_INTERVAL_S = 20.0

# $HOME, not HERMES_HOME: this is exactly where the node_exporter textfile directory
# lives on the monitored host (llmbox services/install-hermes-gateway-cgroup-metrics.sh).
# The BASE name — the writer exports per-daemon files derived from it (see out_path).
_OUT_DEFAULT = "~/.hermes/metrics/hermes-perf.prom"


# ── process identity (which textfile belongs to this process) ────────────────

# The monitored host runs exactly two long-lived Hermes daemons, each a systemd user
# unit:
#   hermes-gateway.service  -> proc "gateway"
#   hermes-serve.service    -> proc "serve"   (it runs the DASHBOARD subcommand;
#   monitoring names the unit, not the subcommand — the naming trap stays pinned)
# The unit name is the identity source because the kernel — not the process — places
# it: every unit process lands in its unit's cgroup and nothing else can forge that.
# The argv subcommand token (t_e6042319 decision A's source) is what EVERY process
# running the same command declares — the hermes-test rig's long-lived ``dashboard
# --isolated`` process resolved "serve", won the lane lock at its first observe and
# starved the production daemon's whole registry out of Prometheus for 1.5 days
# (t_3fe745ab). Decision A's premise — "the unit manager's ExecStart already declares
# the identity" — is completed here: the placement IS the declaration, never an env
# knob (HX002) or config.
_MONITORED_UNITS = {"hermes-serve.service": "serve",
                    "hermes-gateway.service": "gateway"}
_CGROUP_PATH = "/proc/self/cgroup"


def _cgroup_unit_names() -> set[str]:
    """Monitored-unit names in the kernel's cgroup placement of THIS process.

    cgroup v2 lines read ``0::<path>``; v1 keeps ``<hierarchy>:<controllers>:<path>``.
    Path COMPONENTS are compared exactly — a ``hermes-test-serve.service`` placement
    must NOT match ``hermes-serve.service``. Empty set when /proc is absent
    (Windows, containerized surfaces with a namespaced view): no identity, no writer
    — the same fail-closed shape as every non-daemon process.
    """
    try:
        raw = Path(_CGROUP_PATH).read_text(encoding="utf-8")
    except OSError:
        return set()
    found: set[str] = set()
    for line in raw.splitlines():
        path = line.split(":", 2)[-1] if ":" in line else line
        found.update(name for name in path.split("/") if name in _MONITORED_UNITS)
    return found


def process_identity() -> str | None:
    """Writer identity for this process: ``gateway`` | ``serve`` | ``None`` (never write).

    Which MONITORED systemd unit owns this process, read from the kernel's cgroup
    placement — the unit manager's own record, kernel-written and unforgeable
    (t_e6042319 decision A, completed by t_3fe745ab). Fail-closed: no monitored unit
    in the placement -> ``None`` -> NEVER touches the collector directory; that also
    closes the latent hijack where any short-lived Hermes process could win a lane
    lock and export an empty registry. Kanban workers, the TUI, one-shot CLIs,
    test-rig units, Desktop-spawned backends and containerized surfaces all get
    ``None`` — the argv shape is irrelevant (the rig's ``dashboard`` argv is exactly
    the production serve's; only the placement tells them apart).
    """
    units = _cgroup_unit_names()
    for unit, proc in _MONITORED_UNITS.items():
        if unit in units:
            return proc
    return None


_PROC: str | None = None      # cached identity (the placement is fixed for the process lifetime)
_proc_resolved = False


def resolve_identity() -> str | None:
    """Cached :func:`process_identity` for this process."""
    global _PROC, _proc_resolved
    if not _proc_resolved:
        _PROC = process_identity()
        _proc_resolved = True
    return _PROC

_LOCK = threading.Lock()
_START_LOCK = threading.Lock()

# Each series row is [count, sum, b0, b1, ...] with per-bucket (NON-cumulative) counts;
# render() emits the cumulative form the Prometheus text format requires.
_REQUEST: dict[tuple, list] = {}
# Pre-dispatch wait per exchange (card t_e93030ef): middleware receipt → route
# handler body entry, the lane/auth/thread-handoff leg the duration histogram
# cannot separate from the run. Same label set, same bucket ladder (a wait that
# blows the request budget must read on the same ruler); bumps only for routes
# that stamp (see perf_telemetry.note_handler_start) — since card t_10431cf3
# that includes every ws RPC frame (the ws read loop's receive stamp is bound
# as the receipt at dispatch entry; pool replies close from the same holder).
_DISPATCH_WAIT: dict[tuple, list] = {}
_STREAM_TTFB: dict[tuple, list] = {}
_STREAM_TOTAL: dict[tuple, list] = {}
_STREAM_FRAMES: dict[tuple, list] = {}
_EVENTS: dict[tuple, int] = {}
# op -> total observations across every family (excludes UNMATCHED); the eviction
# ranking for the fold. Kept alongside the families under the one lock.
_OP_TOTALS: dict[str, int] = {}
# Turn-build legs (t_e4c49984): key is ``(leg, profile, model, surface)``. The leg NAME is a
# closed vocabulary (turn_legs.LEGS folds anything else), so the cap below ranks and folds
# (profile, model, surface) COMBINATIONS — the only axis that can grow at runtime.
_TURN_LEG: dict[tuple, list] = {}
_LEG_COMBO_TOTALS: dict[tuple, int] = {}

_FAILED = 0        # observe() calls that hit the safety net
_FOLDED_OPS = 0    # ops evicted into UNMATCHED (the "fix normalization" signal)
_FOLDED_LEG_COMBOS = 0  # label combinations evicted into the leg fold
_WRITE_FAILED = 0  # textfile write attempts that failed (series then age — visible via last_write)
_fold_warned = False
_leg_fold_warned = False
_writer_started = False
# Retirement latch for the writer loop. reset() raises it so a thread started under a
# test cannot outlive its teardown (it would loop at production cadence against the real
# collector dir); start_writer() drops it before spawning, so a fresh writer never sees a
# stale stop. Production never calls reset(): exactly one writer per process, forever.
_writer_stopped = False
_lock_handle = None  # this writer's OWN lock sidecar handle, held for the process lifetime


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
        # The kind vocabulary is CLOSED (request|error, dispatch-wait, stream,
        # event-count; unknown kinds are silently ignored by contract).
        if kind in ("request", "error"):  # health: allow HX011 -- every arm is a distinct lock pattern over distinct kwargs; a name->handler table would relocate the lock discipline that IS this function's ADR-293 contract behind an indirection hot-path callers pay
            if ms is not None:
                with _LOCK:
                    _bump_locked(_REQUEST, (proto, surface, op, sc), BUCKETS_S, op,
                                 max(0.0, float(ms) / 1000.0))
        elif kind == "dispatch-wait":
            # t_e93030ef: the wait leg of one timed exchange (receipt -> handler
            # start), sibling of the duration histogram under identical labels.
            # It counts toward op totals like every other family (stream counts
            # three); fold ranking already lives with that law.
            if ms is not None:
                with _LOCK:
                    _bump_locked(_DISPATCH_WAIT, (proto, surface, op, sc), BUCKETS_S,
                                 op, max(0.0, float(ms) / 1000.0))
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


def note_failure() -> None:
    """Count a measurement a caller could not make (a leg with a non-number in it).

    Public because ``turn_legs`` rejects junk before it reaches a family: the rejection IS the
    failure, and the doctrine is that a swallowed measurement is counted, never silent.
    """
    global _FAILED
    with _LOCK:
        _FAILED += 1


def observe_turn_leg(*, leg: str, seconds: float, profile: str, model: str, surface: str) -> bool:
    """One completed turn-build leg (t_e4c49984). Returns whether it was recorded.

    The leg name arrives folded (``turn_legs`` owns the vocabulary); what is enforced HERE is
    that the value is a duration and that the (profile, model, surface) combination fits under
    ``_LEG_COMBO_CAP``. Never raises.
    """
    global _FAILED, _writer_started  # mirrors observe(): the writer starts once, here
    try:
        value = float(seconds)
        if value != value or value < 0.0:  # NaN / negative: a broken clock, not a measurement
            note_failure()
            return False
        combo = (profile, model, surface)
        with _LOCK:
            _admit_leg_combo_locked(combo)  # makes room by folding the lowest-count tail
            row = _TURN_LEG.get((leg,) + combo)
            if row is None:
                row = _TURN_LEG[(leg,) + combo] = [0, 0.0] + [0] * len(BUCKETS_TURN_LEG_S)
            row[0] += 1
            row[1] += value
            idx = bisect.bisect_left(BUCKETS_TURN_LEG_S, value)
            if idx < len(BUCKETS_TURN_LEG_S):
                row[2 + idx] += 1
            fold = (LEG_COMBO_OTHER, LEG_COMBO_OTHER, LEG_COMBO_OTHER)
            if combo != fold:  # the fold never occupies a cap slot (UNMATCHED precedent)
                _LEG_COMBO_TOTALS[combo] = _LEG_COMBO_TOTALS.get(combo, 0) + 1
        if not _writer_started:
            start_writer()
        return True
    except Exception:  # health: allow BLE001 -- last-resort boundary (rpc_metrics doctrine)
        _FAILED += 1
        return False


def _admit_leg_combo_locked(combo: tuple) -> None:
    """LOCK HELD. Above ``_LEG_COMBO_CAP`` combinations, evict the lowest-count one into the
    ``other`` fold to make room, mirroring ``_admit_op_locked`` for a different axis."""
    global _leg_fold_warned, _FOLDED_LEG_COMBOS
    if combo in _LEG_COMBO_TOTALS or len(_LEG_COMBO_TOTALS) < _LEG_COMBO_CAP:
        return
    if not _leg_fold_warned:
        _leg_fold_warned = True
        logger.warning("perf metrics: %d distinct (profile, model, surface) combinations "
                       "(cap %d) — folding the lowest-count tail into %s=%r; a sustained rise "
                       "means a label is varying per turn, fix the label, never the cap",
                       len(_LEG_COMBO_TOTALS), _LEG_COMBO_CAP, "profile", LEG_COMBO_OTHER)
    while len(_LEG_COMBO_TOTALS) >= _LEG_COMBO_CAP:
        victim = min(_LEG_COMBO_TOTALS, key=lambda combo: _LEG_COMBO_TOTALS[combo])
        _LEG_COMBO_TOTALS.pop(victim, None)
        _FOLDED_LEG_COMBOS += 1
        fold = (LEG_COMBO_OTHER, LEG_COMBO_OTHER, LEG_COMBO_OTHER)
        for key in [k for k in _TURN_LEG if k[1:] == victim]:
            src = _TURN_LEG.pop(key)
            dst = _TURN_LEG.get((key[0],) + fold)
            if dst is None:
                _TURN_LEG[(key[0],) + fold] = src
            else:
                for i in range(len(dst)):
                    dst[i] += src[i]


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
    # The tables that key on op (index 2). _TURN_LEG is deliberately NOT swept: its
    # key is (leg, profile, model, surface) — no op axis — and it folds on its own
    # combo cap above; sweeping it here would rewrite MODEL labels (t_ab75162e).
    for table in (_REQUEST, _DISPATCH_WAIT, _STREAM_TTFB, _STREAM_TOTAL,
                  _STREAM_FRAMES):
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
                proc: str, labels: tuple = ("proto", "surface", "op", "status_class", "proc")) -> None:
    out.append(f"# HELP {family} {help_text}")
    out.append(f"# TYPE {family} histogram")
    for key in sorted(table):
        row = table[key]
        named = dict(zip(labels, key + (proc,)))
        base = ",".join(f'{name}="{_esc(value)}"' for name, value in named.items())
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
        _hist_lines(out, "hermes_perf_dispatch_wait_seconds",
                    "Pre-dispatch wait per timed exchange (middleware receipt -> route handler "
                    "body entry): auth plumbing + #407 lane admission + thread handoff "
                    "(card t_e93030ef). Bumped only by routes that stamp; the run leg is the "
                    "request-duration family minus this wait.", _DISPATCH_WAIT, BUCKETS_S, proc)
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
        _hist_lines(out, "hermes_perf_turn_leg_seconds",
                    "Seconds of one turn-build leg (t_e4c49984), one observation per leg per "
                    "turn: worker_spawn, imports, plugin_load, tool_registry, mcp_discovery, "
                    "context_build, memory_recall, provider_select, first_token_wait (anything "
                    "else folds to other). first_token_wait is the WHOLE wait -- turn start "
                    "(spawn on the managed path) to first token; other legs are sub-measures "
                    "inside it -- never sum them. Labels are the complete cardinality budget: "
                    "NO session label, and (profile, model, surface) combinations are capped. "
                    "Ladder runs to 300 s because a cold build has been measured past 30.",
                    _TURN_LEG, BUCKETS_TURN_LEG_S, proc,
                    labels=("leg", "profile", "model", "surface", "proc"))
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
        out.append("# HELP hermes_perf_metrics_leg_combo_folds_total (profile, model, surface) "
                   "combinations folded out of hermes_perf_turn_leg_seconds by the cardinality "
                   "cap. A rise means one of those labels is varying per turn (a leak, not a "
                   "deployment) — fix the label, never the cap.")
        out.append("# TYPE hermes_perf_metrics_leg_combo_folds_total counter")
        out.append(f"hermes_perf_metrics_leg_combo_folds_total{proc_label} {_FOLDED_LEG_COMBOS}")
        out.append("# HELP hermes_perf_metrics_failures_total observe()/write attempts "
                   "swallowed by the last-resort boundary (counted, never silent).")
        out.append("# TYPE hermes_perf_metrics_failures_total counter")
        out.append(f"hermes_perf_metrics_failures_total{proc_label} {_FAILED + _WRITE_FAILED}")
        return "\n".join(out) + "\n"


# ── textfile transport ───────────────────────────────────────────────────────


def out_path() -> Path:
    """The textfile for THIS process: ``hermes-perf-<proc>.prom``.

    Deliberately NOT env-overridable (HX002: no new knobs on an always-on card): the
    collector directory is a convention, not a deployment choice. Tests retarget by
    monkeypatching ``_OUT_DEFAULT`` or passing ``path=`` to :func:`write_textfile`.
    A process with no writer identity gets the ``none`` name — unreachable through
    the writer thread (:func:`start_writer` refuses), but render()/write_textfile()
    stay callable from tests and diagnostics.
    """
    base = Path(os.path.expanduser(_OUT_DEFAULT))
    return base.with_name(f"{base.stem}-{resolve_identity() or 'none'}{base.suffix}")


def write_textfile(path: Path | None = None) -> bool:
    """Render + atomic tmp+rename into the collector directory. Returns success.

    The tmp name ends in ``.tmp`` (node_exporter ignores ``*.prom.tmp``), and lives in
    the same directory so ``os.replace`` is atomic on the same filesystem.
    """
    global _WRITE_FAILED
    target = Path(path) if path is not None else out_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        text = render()
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        tmp.write_text(text, encoding="utf-8")  # windows-footgun: ok — Prometheus text format is strict UTF-8 without BOM
        os.replace(tmp, target)
        return True
    except OSError:
        _WRITE_FAILED += 1  # the series age visibly: last_write_timestamp goes stale
        return False


def _writer_lock_path(data: Path) -> Path:
    """The stable flock anchor for a data file: ``.<stem>.lock`` beside it.

    The data file ITSELF can carry no useful flock — every tick replaces it via
    ``os.replace`` (new inode, old fd locks a zombie). The sidecar never rotates,
    is hidden (dot-prefixed) and is not ``*.prom``, so node_exporter ignores it.
    The legacy shared file maps to the legacy ``.hermes-perf.lock`` by the same
    rule, so a mixed-version window (old-code writer still holding it) is swept
    correctly: locked means alive, leave it alone.
    """
    return data.parent / f".{data.stem}.lock"


def _acquire_writer_lock(target: Path | None = None) -> bool:
    """Once per process: become the sole writer for THIS identity's file.

    Replaces the retired global ``.hermes-perf.lock`` (t_e6042319): a holder switch
    used to silently black out the loser's whole registry, so per-daemon files each
    get their own lock and a booting daemon never has to WIN a directory. flock is
    held on the open handle for the process lifetime (released by the kernel on
    death, so a crashed holder never wedges the file). Without fcntl (Windows)
    there is no central pipeline here — write directly.
    """
    global _lock_handle
    if _lock_handle is not None:
        return True
    if fcntl is None:
        _lock_handle = "noop"
        return True
    handle = None
    try:
        directory = (target if target is not None else out_path()).parent
        directory.mkdir(parents=True, exist_ok=True)
        handle = open(_writer_lock_path(target if target is not None else out_path()),
                      "a+b")  # held for the process lifetime
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_handle = handle
        return True
    except OSError:
        if handle is not None:
            handle.close()
        return False


def _sweep_stale_files() -> int:
    """Boot sweep: delete collector files whose writer flock is FREE (t_e6042319).

    node_exporter serves the directory, so a crashed/updated writer's last file
    would otherwise be exported forever as if live, and the legacy shared
    ``hermes-perf.prom`` would keep dashboards reading a dead no-``proc`` file.
    A LOCKED file is a live writer — never touched (the flock IS the liveness
    probe; staleness precedent: hermes_cli/plugins_state.py). Runs once when the
    writer thread starts, before this process takes its own lock, so the previous
    generation's residue goes first. Returns the number of files removed.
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
            continue  # a live writer holds this identity's lock
        try:
            stale.unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass  # vanished mid-sweep: fine, the next boot re-checks
        finally:
            if handle is not None:
                handle.close()  # release; the owner below can take it normally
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
    (``process_identity()`` -> None, t_e6042319): kanban workers, the TUI,
    one-shot CLIs and test-rig units keep counting in memory but never touch the
    collector directory — under the old global lock any of them could win it and
    export an empty registry. Also refuses under the pytest harness
    (``PYTEST_CURRENT_TEST``):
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
    global _writer_stopped, _lock_handle, _PROC, _proc_resolved
    global _FOLDED_LEG_COMBOS, _leg_fold_warned
    with _LOCK:
        for table in (_REQUEST, _DISPATCH_WAIT, _STREAM_TTFB, _STREAM_TOTAL,
                      _STREAM_FRAMES, _TURN_LEG):
            table.clear()
        _EVENTS.clear()
        _OP_TOTALS.clear()
        _LEG_COMBO_TOTALS.clear()
        _FAILED = _FOLDED_OPS = _WRITE_FAILED = _FOLDED_LEG_COMBOS = 0
        _fold_warned = _leg_fold_warned = False
        _writer_started = False
        _writer_stopped = True
        _PROC = None
        _proc_resolved = False  # a test that swaps the cgroup placement must re-resolve identity
        if _lock_handle not in (None, "noop"):
            _lock_handle.close()
        _lock_handle = None
