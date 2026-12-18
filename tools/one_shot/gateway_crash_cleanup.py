#!/usr/bin/env python3
"""Detect and clean up debris after the Hermes gateway dies a hard death.

Motivation (incident 2026-12-01): the fleet gateway was SIGKILLed with ~30+
absorbed orphans in its cgroup; systemd then restarted the unit, leaving
behind broken profile configs, failed user units, stale kanban claims, and
log spam. This tool detects that death class from the journal, runs a fixed
checklist (C1-C12), and repairs only the safe classes.

Modes:
  --detect-only  classify the last gateway death; run no checks.
  --dry-run      (default) run every check; preview mutations, change nothing.
  --run          perform SAFE mutations; GATED ones only when named via --only.

Checks (risk class in parentheses):
  C1 unit-death classification + blast count      (SAFE/report)
  C2 orphan kanban workers, gated kill            (GATED)
  C3 zombie processes                             (REPORT)
  C4 stale kanban claims (dead worker pids)       (SAFE reclaim)
  C5 broken profile config.yaml ('{}'-prefix repair)(SAFE repair / else REPORT)
  C6 failed enabled user units                    (REPORT; reset-failed SAFE for inactive hermes-*)
  C7 gateway log-spam watchdog                    (REPORT)
  C8 sqlite quick_check + oversized WALs          (REPORT)
  C9 webhook listener health                      (REPORT)
  C10 cron jobs that should have fired in the outage (REPORT)
  C11 disk headroom on /                          (REPORT)
  C12 scratch litter written around the death     (REPORT)

Exit codes: 0 clean/incident handled, 10 nothing to do (no incident, too old,
or already handled), 20 reports pending (cards needed), 30 error.

State files (the only paths this tool writes, besides --report):
  <HERMES_HOME>/state/gateway-crash-cleanup.last.json   idempotence key
  <HERMES_HOME>/state/gateway-crash-cleanup.log.jsonl   append-only history

Stdlib plus two repo imports: hermes_constants (stdlib-only) and hermes_yaml
(the ruamel-backed parser Hermes actually reads configs with — C5's oracle).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, UTC
from enum import Enum
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from hermes_constants import get_hermes_home

EXIT_OK = 0
EXIT_NOTHING = 10
EXIT_REPORTS = 20
EXIT_ERROR = 30

KANBAN_WORKER_ARGV = "hermes_cli.kanban_worker_client"
WEBHOOK_HEALTH_URL = "http://127.0.0.1:8644/health"
WAL_REPORT_BYTES = 256 * 1024 * 1024
# Above this, C8 degrades to open+schema readability (see check_c8 docstring).
C8_SIZE_LIMIT_BYTES = 256 * 1024 * 1024
SCRATCH_REPORT_BYTES = 100 * 1024 * 1024
SPAM_THRESHOLD = 60
DISK_FREE_REPORT_PCT = 10.0


class DeathClass(str, Enum):
    HARD = "hard"
    GRACEFUL = "graceful"
    OOM = "oom"
    NOTHING = "nothing"


# "code=killed, status=9/KILL" / "status=6/ABRT" / "code=dumped"
_HARD_EXIT_RE = re.compile(r"Main process exited, code=(?:killed, status=(?:9/KILL|6/ABRT)|dumped)")
_KILL_LINE_RE = re.compile(r"Killing process (\d+) \(\S.*?\) with signal SIGKILL")
_OOM_RESULT_RE = re.compile(r"Failed with result 'oom-kill'")
_GRACEFUL_RE = re.compile(r"Deactivated successfully|Scheduled restart job|Received signal SIG(TERM|INT); cancelling")


# ---------------------------------------------------------------- primitives


def subprocess_run(argv: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess:
    """The single seam for every external observation/mutation. Tests inject a fake."""
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        check=False,  # every caller branches on returncode; a failing probe is data, not a crash
    )


def message_text(entry: dict) -> str:
    """journalctl -o json MESSAGE: str, or a list of numbers for non-UTF8 payloads."""
    msg = entry.get("MESSAGE", "")
    if isinstance(msg, list):
        return bytes(bytearray(msg)).decode("utf-8", "replace")
    return str(msg)


def parse_realtime_ts(entry: dict) -> datetime | None:
    raw = entry.get("__REALTIME_TIMESTAMP")
    try:
        return datetime.fromtimestamp(int(raw) / 1_000_000, tz=UTC)
    except (TypeError, ValueError):
        return None


def classify_journal_events(events: list[tuple[datetime | None, str]]) -> tuple[DeathClass, int, datetime | None]:
    """Classify the unit death found in journal events (chronological (ts, message)).

    The LAST death marker wins: an oom-kill earlier in the lookback window
    must not mask a later manual SIGKILL (both classes present in one day on
    the incident box). Within one OOM event systemd logs the hard-exit line
    BEFORE the oom-kill result, so last-marker-wins still classifies it OOM.
    Priority when the newest marker is ambiguous: hard kill beats the
    graceful markers, because Restart=always logs "Scheduled restart job"
    after a crash too. The blast count is the number of per-process SIGKILL
    lines systemd logged after the fatal exit marker.
    """
    last_hard_idx: int | None = None
    last_hard_ts: datetime | None = None
    last_oom_idx: int | None = None
    saw_oom = False
    saw_graceful = False
    for idx, (ts, msg) in enumerate(events):
        if _OOM_RESULT_RE.search(msg):
            saw_oom, last_oom_idx = True, idx
        if _HARD_EXIT_RE.search(msg):
            last_hard_idx, last_hard_ts = idx, ts
        elif _GRACEFUL_RE.search(msg):
            saw_graceful = True
    if last_hard_idx is not None and (last_oom_idx is None or last_hard_idx > last_oom_idx):
        blast = sum(1 for _, msg in events[last_hard_idx:] if _KILL_LINE_RE.search(msg))
        return DeathClass.HARD, blast, last_hard_ts
    if saw_oom:
        return DeathClass.OOM, 0, last_hard_ts
    if saw_graceful:
        return DeathClass.GRACEFUL, 0, None
    return DeathClass.NOTHING, 0, None


def _iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.strip())
    except (TypeError, ValueError):
        return None


class SystemdUnavailable(RuntimeError):
    pass


def query_gateway_state(run: Callable, unit: str) -> dict:
    """ExecMainStartTimestamp, ExecMainPID, NRestarts, ActiveState by KEY= name.

    No ``--value``: systemd does NOT echo properties in query order (live box
    2026-12-01 printed NRestarts first), so positional parsing silently
    misbinds. Parse ``Key=Value`` lines keyed by name instead.
    """
    argv = [
        "systemctl", "--user", "show", unit,
        "-p", "ExecMainStartTimestamp", "-p", "ExecMainPID", "-p", "NRestarts",
        "-p", "ActiveState",
    ]
    proc = run(argv, timeout=15)
    props: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep:
            props[key] = value.strip()
    if not props:
        raise SystemdUnavailable(f"systemctl show returned {(proc.stdout or '').strip()!r}")
    start_raw = props.get("ExecMainStartTimestamp", "")
    return {
        "start_ts": _parse_systemd_ts(start_raw),
        "start_raw": start_raw,
        "pid": int(props["ExecMainPID"]) if props.get("ExecMainPID", "").isdigit() else 0,
        "n_restarts": int(props["NRestarts"]) if props.get("NRestarts", "").isdigit() else 0,
        "active": props.get("ActiveState", ""),
    }


def _parse_systemd_ts(value: str) -> datetime | None:
    # systemd prints e.g. "Tue 2026-12-01 05:34:15 UTC"; 'N' when never started.
    if value in ("", "N/A", "N"):
        return None
    try:
        parsed = datetime.strptime(value, "%a %Y-%m-%d %H:%M:%S %Z").replace(tzinfo=UTC)
    except ValueError:
        return _iso(value)
    return parsed


def fetch_journal(run: Callable, unit: str, since: datetime, until: datetime) -> list[dict]:
    argv = [
        "journalctl", "--user", "-u", unit, "--no-pager", "-o", "json",
        "--since", since.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "--until", until.strftime("%Y-%m-%d %H:%M:%S UTC"),
    ]
    proc = run(argv, timeout=60)
    events: list[dict] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    events.sort(key=lambda entry: int(entry.get("__REALTIME_TIMESTAMP") or 0))
    return events


# ----------------------------------------------------------------- idempotence


def idempotence_key(pid: int, start_raw: str) -> str:
    return f"{pid}:{start_raw}"


def already_handled(last_record: dict | None, key: str) -> bool:
    return bool(last_record) and last_record.get("key") == key


def load_last_record(state_dir: Path) -> dict | None:
    try:
        return json.loads((state_dir / "gateway-crash-cleanup.last.json").read_text())  # windows-footgun: ok — Linux-only one-shot (journalctl/systemd); this state file is ASCII JSON written by this tool at :245
    except (OSError, ValueError):
        return None


def save_last_record(state_dir: Path, record: dict) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "gateway-crash-cleanup.last.json").write_text(json.dumps(record, indent=1) + "\n")  # windows-footgun: ok — Linux-only one-shot; UTF-8 JSON written and read back by this tool on the same host


# ------------------------------------------------------------------------ C5


def repair_curly_prefix(text: str, yaml_parses: Callable[[str], bool]) -> str | None:
    """Return the repaired text for the exact '{}' first-line defect, else None.

    A literal ``{}`` as the entire first line followed by a YAML mapping is the
    only defect repaired: the remainder must parse on its own. Anything else is
    left for a REPORT card.
    """
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "{}":
        return None
    remainder = "".join(lines[1:])
    if not remainder.strip() or not yaml_parses(remainder):
        return None
    return remainder


def consumer_yaml_load() -> Callable[[str], object] | None:
    """The repo's ``hermes_yaml.safe_load`` — the parser that will actually
    read these configs — or None when this interpreter cannot import it.

    PyYAML is deliberately NOT a fallback. The round-1 differential (reviewer
    harness, 22 shapes, 2026-12-01) measured PyYAML accepting a duplicate-key
    document the consumer rejects with DuplicateKeyError: a PyYAML-oracled
    '{}}' repair reported FIXED on bytes Hermes still could not read. A weaker
    parser must not vouch for the consumer's files.
    """
    try:
        import hermes_yaml  # repo root (sys.path inserted above); ruamel-backed
    except ImportError:
        return None
    return hermes_yaml.safe_load


def yaml_parses_or_none(text: str) -> bool | None:
    """True/False per the CONSUMER's parser; None when it is unreachable.

    None makes C5 skip loudly: guessing with a weaker oracle is how silent
    config corruption ships.
    """
    load = consumer_yaml_load()
    if load is None:
        return None
    try:
        load(text)
        return True
    except Exception:  # health: allow BLE001 -- any consumer failure means the config does not parse; that IS the C5 defect class (reviewed round 1: hermes_yaml is the oracle, no weaker-parser fallback)
        return False


# ------------------------------------------------------------------------ C4


def select_stuck_task_runs(rows: list[tuple], pid_alive: Callable[[int], bool]) -> list[tuple]:
    """Rows are (task_id, worker_pid); keep those whose worker pid is dead."""
    return [row for row in rows if row[1] and not pid_alive(int(row[1]))]


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)  # windows-footgun: ok — Linux-only liveness probe of a systemd-managed gateway PID (psutil-free by reviewed design)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _is_profile_home(home: Path) -> bool:
    return home.parent.name == "profiles"


_BOARD_FENCE_ENV = ("HERMES_KANBAN_DB", "HERMES_KANBAN_TASK", "HERMES_DELEGATED_CHILD_CONTEXT")


def active_board_fence() -> list[str]:
    """Dispatcher-fence vars set in THIS terminal, pinning board resolution.

    ``kanban_db._explicit_board_intent_pinned()`` (via
    ``agent.delegation_context``) treats a dispatched worker
    (``HERMES_KANBAN_TASK``) or delegated child (``HERMES_DELEGATED_CHILD_CONTEXT``)
    as machine intent: ``_board_path`` (kanban_db.py:553-556) then makes the
    ``HERMES_KANBAN_DB`` pin OUTRANK an explicit ``--board``. A C4 reclaim
    argv run from such a terminal mutates the PINNED board, not the scanned
    one (round-2 measurement: --board catsdb resolved to
    island-of-misfit-cards). The fence vars must never be stripped from the
    child env — they ARE the board isolation.
    """
    return [name for name in _BOARD_FENCE_ENV if os.environ.get(name, "").strip()]


def shared_home(home: Path) -> Path:
    """The fleet root: profile homes are <shared>/profiles/<name>."""
    return home.parent.parent if _is_profile_home(home) else home


def profiles_root(home: Path) -> Path:
    return home.parent if _is_profile_home(home) else home / "profiles"


def iter_kanban_dbs(home: Path) -> list[dict]:
    """Every board DB with the CLI board slug that EXACTLY addresses it.

    ``hermes kanban --board <slug>`` resolves ``default`` to
    ``<root>/kanban.db`` and any other slug to
    ``<root>/kanban/boards/<slug>/kanban.db`` (kanban_db._board_path; OUTSIDE
    the dispatcher fence an explicit ``--board`` outranks the
    HERMES_KANBAN_DB pin, INSIDE it the pin wins — check_c4 holds reclaims
    when :func:`active_board_fence` is non-empty rather than trusting the
    slug here). A row whose
    board is None is therefore UNADDRESSABLE and C4 refuses to reclaim it: an
    argv without ``--board`` falls through to get_current_board() and silently
    targets whatever board is current (measured 2026-12-01: current ==
    island-of-misfit-cards, NOT the shared DB). The legacy ``boards/default/``
    husk is not what the ``default`` slug resolves to, so it maps to None.
    """
    shared = shared_home(home)
    found: list[dict] = []
    if (shared / "kanban.db").exists():
        found.append({"db": shared / "kanban.db", "board": "default", "home": shared})
    for db in sorted((shared / "kanban" / "boards").glob("*/kanban.db")):
        slug = db.parent.name
        found.append({"db": db, "board": None if slug == "default" else slug, "home": shared})
    return found


# ----------------------------------------------------------------------- C10

_CRON_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))


def _cron_field_matches(spec: str, value: int, lo: int, hi: int) -> bool:
    for part in spec.split(","):
        part = part.strip()
        step = 1
        if "/" in part:
            part, _, step_s = part.partition("/")
            if not step_s.isdigit() or int(step_s) < 1:
                return False
            step = int(step_s)
        if part in ("*", ""):
            start, end = lo, hi
        elif "-" in part:
            a, _, b = part.partition("-")
            if not (a.isdigit() and b.isdigit()):
                return False
            start, end = int(a), int(b)
        elif part.isdigit():
            start = end = int(part)
        else:
            return False
        if start <= value <= end and (value - start) % step == 0:
            return True
    return False


def cron_fires_in(expr: str, start: datetime, end: datetime) -> bool:
    """True if a 5-field crontab expression fires on any minute in [start, end]."""
    fields = expr.split()
    if len(fields) != 5:
        return False
    minute, hour, dom, month, dow = fields
    cursor = start.replace(second=0, microsecond=0)
    end_minute = end.replace(second=0, microsecond=0)
    steps = 0
    while cursor <= end_minute and steps < 44640:  # cap at 31 days of minutes
        dow_value = (cursor.weekday() + 1) % 7  # cron: 0=Sunday, 7 also Sunday
        dom_restricted = dom != "*"
        dow_restricted = dow != "*"
        dom_ok = _cron_field_matches(dom, cursor.day, *(_CRON_FIELD_RANGES[2]))
        dow_ok = (_cron_field_matches(dow, dow_value, *(_CRON_FIELD_RANGES[4]))
                  or (dow_value == 0 and _cron_field_matches(dow, 7, *(_CRON_FIELD_RANGES[4]))))
        # Vixie-cron day semantics: both fields restricted -> OR; only one
        # restricted -> that one alone decides (an unrestricted '*' must not
        # match-everything the restricted field rejected).
        if dom_restricted and dow_restricted:
            day_ok = dom_ok or dow_ok
        elif dow_restricted:
            day_ok = dow_ok
        else:
            day_ok = dom_ok
        if (day_ok
                and _cron_field_matches(minute, cursor.minute, *(_CRON_FIELD_RANGES[0]))
                and _cron_field_matches(hour, cursor.hour, *(_CRON_FIELD_RANGES[1]))
                and _cron_field_matches(month, cursor.month, *(_CRON_FIELD_RANGES[3]))):
            return True
        cursor += timedelta(minutes=1)
        steps += 1
    return False


def _zoneinfo_or_utc(tzname: str):
    """ZoneInfo for a resolved zone name; unknown names assess as UTC.

    Never None and never a drop: an unresolvable zone must not make a job
    invisible (round-1 rule, kept for the inherited chain).
    """
    try:
        return ZoneInfo(tzname)
    except Exception:  # health: allow BLE001 -- reviewed contract (round 2): unknown zone -> assessed as UTC, never dropped
        return ZoneInfo("UTC")


def configured_timezone_name(config_path: Path) -> str:
    """The profile's own config.yaml ``timezone:`` read through Hermes' seam.

    Same backend ``hermes_time._resolve_timezone_name`` uses
    (``hermes_cli.config_backend.read_config_doc``); when the backend cannot
    be imported the CONSUMER parser (``hermes_yaml``, C5's oracle) reads the
    bytes. No answer at all returns ``""`` and the caller falls to the next
    chain link — a missing answer must never silently mean UTC-by-default.
    """
    doc = None
    try:
        from hermes_cli.config_backend import config_exists, read_config_doc
        if config_exists(config_path):
            doc = read_config_doc(config_path)
    except Exception:  # health: allow BLE001 -- reviewed contract (rounds 2-3): no answer -> "" -> server-local, never a weaker parser
        doc = None
    if doc is None:
        load = consumer_yaml_load()
        if load is None or not config_path.is_file():  # config-reader: ok — consumer fallback when the config backend is unimportable; recovery one-shot, never a weaker parser
            return ""
        try:
            doc = load(config_path.read_text(encoding="utf-8"))  # config-reader: ok — hermes_yaml (the ruamel-backed consumer), same fallback as above  # windows-footgun: ok — BOM-stripping (utf-8-sig) would change the raw bytes fed to the reviewed consumer oracle; Hermes writers do not BOM config.yaml on Linux hosts
        except Exception:  # health: allow BLE001 -- unreadable config -> "" -> server-local, same as a missing timezone key (reviewed round 2)
            return ""
    if isinstance(doc, dict):
        tz = doc.get("timezone", "")
        if isinstance(tz, str) and tz.strip():
            return tz.strip()
    return ""


def _env_timezone_may_speak(profile_config: Path | None) -> bool:
    """Does ``HERMES_TIMEZONE`` speak for the payload owning ``profile_config``?

    Hermes: a fire for a profile OTHER than the process's own runs under
    multiplex semantics (``cron/plugin_api._home_scope`` →
    ``routed_profile_fire``), and ``hermes_time._env_timezone`` (:67-75)
    then returns "" — the env var holds only the launch/default profile's
    value and NEVER speaks for a routed profile (round-3 finding A2: it
    leaked NY into 6 of 12 profile homes that have no ``timezone:`` key).
    ``profile_config=None`` means "the process's own home" (an operator
    running the tool by hand), which is the launch home by definition.
    Home identity compares through Hermes' own ``hermes_home_key`` seam.
    """
    if profile_config is None:
        return True
    payload_home = Path(profile_config).parent
    try:
        from hermes_constants import get_hermes_home as _ghh, hermes_home_key
        return hermes_home_key(payload_home) == hermes_home_key(_ghh())
    except Exception:  # health: allow BLE001 -- reviewed fallback (round 3/A2): hermes_constants not importable -> pure-Python HERMES_HOME comparison
        # hermes_constants unreachable: compare against the process home
        # directly (never via a name the failed import may not have bound).
        return payload_home == Path(os.environ.get("HERMES_HOME", "") or (Path.home() / ".hermes")).expanduser()


def _profile_schedule_zone(profile_config: Path | None):
    """Where Hermes schedules jobs that declare no timezone of their own.

    Mirrors cron/jobs.py:1243 (``zone = job_zone or get_timezone() or
    base_time.tzinfo``) with hermes_time's order, corrected for routing:
    ``HERMES_TIMEZONE`` FIRST but only for the launch home's own payload
    (:func:`_env_timezone_may_speak`) — routed profiles go straight to their
    own ``config.yaml`` ``timezone:`` — then server local. Resolved PER
    PAYLOAD — profiles run different zones, and a process-wide read
    mis-slotted every other-profile no-tz job (round-2 finding A: 6 of 96
    live profile-inherit cases; round-3 finding A2: env leaked past it).
    """
    name = ""
    if _env_timezone_may_speak(profile_config):
        name = os.environ.get("HERMES_TIMEZONE", "").strip()
    if not name:
        config = profile_config if profile_config is not None else get_hermes_home() / "config.yaml"
        name = configured_timezone_name(config)
    if name:
        return _zoneinfo_or_utc(name)
    local = datetime.now().astimezone().tzinfo
    return local if local is not None else ZoneInfo("UTC")


def missed_cron_jobs(jobs_payload: dict, death: datetime, restart: datetime,
                     profile_config: Path | None = None) -> list[str]:
    """Job ids whose schedule should have fired inside [death, restart].

    Hermes evaluates each cron job in a zone resolved per job (declared
    ``timezone``, else the profile's effective zone — see
    :func:`_profile_schedule_zone`); comparing the UTC outage window against
    the wrong wall clock FALSE-PASSED / FALSE-MISSED real jobs (round-1:
    declared-tz; round-2: profile-inherit). ``profile_config`` is the
    ``config.yaml`` of the profile OWNING this jobs.json payload;
    ``HERMES_TIMEZONE`` is consulted only when that config belongs to the
    process's launch home (or is omitted) — a routed profile never inherits
    the env zone (round-3 finding A2). Unknown zone names assess as UTC,
    never dropped.
    """
    missed: list[str] = []
    profile_zone = None  # lazy: only payloads holding a no-tz cron job pay the config read
    for job in (jobs_payload or {}).get("jobs", []):
        if not job.get("enabled", True):
            continue
        sched = job.get("schedule") or {}
        kind = sched.get("kind")
        last_run = _iso(job.get("last_run_at") or "")
        if kind == "cron" and sched.get("expr"):
            tzname = str(job.get("timezone") or "").strip()
            if tzname:
                zone = _zoneinfo_or_utc(tzname)
            else:
                if profile_zone is None:
                    profile_zone = _profile_schedule_zone(profile_config)
                zone = profile_zone
            lo, hi = (death.astimezone(zone), restart.astimezone(zone)) \
                if (death.tzinfo and restart.tzinfo) else (death, restart)
            if cron_fires_in(sched["expr"], lo, hi):
                missed.append(str(job.get("id")))
        elif kind == "interval" and last_run is not None:
            due = last_run + timedelta(minutes=int(sched.get("minutes") or 0))
            if death <= due <= restart:
                missed.append(str(job.get("id")))
        elif kind == "once":
            run_at = _iso(sched.get("run_at") or "")
            if run_at is not None and death <= run_at <= restart and (last_run is None or last_run < run_at):
                missed.append(str(job.get("id")))
    return missed


# -------------------------------------------------------------- check plumbing


def default_health_fetch(url: str = WEBHOOK_HEALTH_URL) -> dict:
    """Single network touchpoint, injectable so tests never touch the live gateway."""
    with urllib.request.urlopen(url, timeout=5) as resp:
        return json.loads(resp.read().decode())


@dataclass
class CheckResult:
    check_id: str
    status: str  # PASS | FIXED | REPORT | SKIP
    detail: str
    data: dict = field(default_factory=dict)


@dataclass
class Context:
    mode: str  # detect | dry-run | run
    only: frozenset[str]
    run: Callable
    home: Path
    now: datetime
    gateway: dict
    death_ts: datetime | None
    incident: dict
    yaml_parses: Callable[[str], bool | None] = yaml_parses_or_none
    pid_alive: Callable[[int], bool] = pid_alive
    health_fetch: Callable[[str], dict] = default_health_fetch

    def mutates(self, check_id: str, gated: bool) -> bool:
        if self.mode != "run":
            return False
        return not gated or check_id in self.only


def check_c2_orphan_workers(ctx: Context) -> CheckResult:
    proc = ctx.run(["ps", "-eo", "pid=,ppid=,etimes=,args="], timeout=20)
    gateway_pid = ctx.gateway["pid"]
    gateway_age = (ctx.now - ctx.gateway["start_ts"]).total_seconds() if ctx.gateway["start_ts"] else None
    if gateway_age is None:
        return CheckResult("C2", "SKIP", "no gateway start timestamp")
    orphans: list[int] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4 or KANBAN_WORKER_ARGV not in parts[3]:
            continue
        pid, ppid, etimes = int(parts[0]), int(parts[1]), int(parts[2])
        if etimes > gateway_age and ppid != gateway_pid and ctx.pid_alive(pid):
            orphans.append(pid)
    if not orphans:
        return CheckResult("C2", "PASS", "no orphan kanban workers")
    if not ctx.mutates("C2", gated=True):
        return CheckResult("C2", "REPORT", f"{len(orphans)} orphan worker(s) older than gateway: {orphans}",
                           {"pids": orphans})
    killed = terminate_then_kill(orphans, ctx.pid_alive)
    return CheckResult("C2", "FIXED", f"terminated {killed}/{len(orphans)} orphan workers", {"pids": orphans})


def terminate_then_kill(pids: list[int], alive: Callable[[int], bool], grace_s: float = 10.0) -> int:
    """SIGTERM, wait up to grace_s, SIGKILL survivors. Returns pids that are now gone."""
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline and any(alive(pid) for pid in pids):
        time.sleep(0.5)
    for pid in pids:
        if alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)  # windows-footgun: ok — SIGKILL is the exact reviewed death class; the gateway is a systemd unit on Linux hosts only
            except ProcessLookupError:
                pass
    return sum(1 for pid in pids if not alive(pid))


def check_c3_zombies(ctx: Context) -> CheckResult:
    proc = ctx.run(["ps", "-eo", "stat=,pid=,ppid="], timeout=20)
    zombies = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0].startswith("Z"):
            zombies.append({"pid": int(parts[1]), "ppid": int(parts[2])})
    if not zombies:
        return CheckResult("C3", "PASS", "no zombie processes")
    for zombie in zombies:
        parent = ctx.run(["ps", "-p", str(zombie["ppid"]), "-o", "comm="], timeout=10)
        zombie["parent"] = (parent.stdout or "?").strip()
    return CheckResult("C3", "REPORT", f"{len(zombies)} zombie(s); unkillable, reap via parent "
                                       f"{sorted({z['ppid'] for z in zombies})} (see card t_565dfccc)",
                       {"zombies": zombies})


def check_c4_stale_claims(ctx: Context) -> CheckResult:
    stuck: list[dict] = []
    unreadable: list[str] = []
    for entry in iter_kanban_dbs(ctx.home):
        uri = f"file:{entry['db']}?mode=ro"
        try:
            con = sqlite3.connect(uri, uri=True)
            rows = list(con.execute("select task_id, worker_pid from task_runs where status='running'"))
            con.close()
        except sqlite3.Error as exc:
            unreadable.append(f"{entry['db']}: {exc}")
            continue
        for task_id, worker_pid in select_stuck_task_runs(rows, ctx.pid_alive):
            stuck.append({"task": task_id, "pid": worker_pid, "db": str(entry["db"]), "board": entry["board"]})
    if unreadable:
        return CheckResult("C4", "REPORT", "cannot read board DB(s): " + "; ".join(unreadable)[:400])
    if not stuck:
        return CheckResult("C4", "PASS", "no stale running claims with dead workers")
    fence = active_board_fence()
    if fence:
        # Round-2 finding B: inside the dispatcher fence --board does NOT
        # outrank the HERMES_KANBAN_DB pin (kanban_db._board_path:553-556),
        # so every reclaim argv here would mutate the PINNED board instead of
        # the DB the row was scanned from. Hold them all and tell the human
        # where to run them; stripping the fence vars from the child env is
        # forbidden — that fence is the board isolation itself.
        return CheckResult("C4", "REPORT",
                           f"{len(stuck)} stale claim(s) held: board fence active "
                           f"({', '.join(fence)}), so --board is overruled by the pin "
                           f"here — run the reclaims from an operator shell: "
                           f"{[(item['task'], item['board']) for item in stuck]}"[:400],
                           {"stuck": stuck, "fence": fence})
    held = [item for item in stuck if not item["board"]]
    if not ctx.mutates("C4", gated=False):
        note = f"; {len(held)} unaddressable by slug (would be held)" if held else ""
        return CheckResult("C4", "SKIP", f"dry-run: would reclaim {len(stuck)} claim(s): "
                                         f"{[item['task'] for item in stuck]}{note}", {"stuck": stuck})
    reclaimed = 0
    for item in stuck:
        if not item["board"]:
            continue  # never let --board fall through to the CURRENT board's DB
        argv = ["hermes", "kanban", "--board", item["board"],
                "reclaim", item["task"], "--reason", "gateway-crash-cleanup"]
        env_proc = ctx.run(argv, timeout=60)
        reclaimed += 1 if env_proc.returncode == 0 else 0
    if held:
        return CheckResult("C4", "REPORT",
                           f"reclaimed {reclaimed}/{len(stuck) - len(held)} addressable claim(s); held "
                           f"{len(held)} in DBs no board slug resolves to (human needed): "
                           f"{[(item['task'], str(item['db'])) for item in held]}"[:400],
                           {"stuck": stuck, "held": [item["task"] for item in held]})
    status = "FIXED" if reclaimed == len(stuck) else "REPORT"
    return CheckResult("C4", status, f"reclaimed {reclaimed}/{len(stuck)} stale claim(s)", {"stuck": stuck})


def check_c5_profile_configs(ctx: Context) -> CheckResult:
    config_paths = [ctx.home / "config.yaml"] + sorted(profiles_root(ctx.home).glob("*/config.yaml"))
    if ctx.yaml_parses("x: 1") is None:
        return CheckResult("C5", "SKIP", "hermes_yaml (the config consumer) unreachable in this "
                                         "interpreter; refusing weaker-parser assessment")

    def ok(path: Path) -> bool:
        # RAW byte scan by design; markers below are per-call escapes accepted by the guard.
        verdict = ctx.yaml_parses(path.read_text(encoding="utf-8"))  # config-reader: ok — defect is unparseable YAML, invisible to a parsing backend; recovery one-shot  # windows-footgun: ok — raw-byte verdict (reviewed C5 oracle contract): utf-8-sig would strip a BOM before the consumer sees it
        return bool(verdict) if verdict is not None else True

    broken: list[str] = []
    repaired: list[str] = []
    for path in config_paths:
        if not path.is_file() or ok(path):  # config-reader: ok — raw recovery scan, see note above
            continue
        candidate = repair_curly_prefix(path.read_text(encoding="utf-8"),  # config-reader: ok — same raw scan  # windows-footgun: ok — raw-byte repair scan (reviewed): the candidate must carry every reviewed byte except the {} prefix
                                        lambda body: ctx.yaml_parses(body) is True)
        if candidate is None:
            broken.append(str(path))
        elif ctx.mutates("C5", gated=False):
            path.write_text(candidate)  # windows-footgun: ok — writes back exactly the bytes read, minus the {} prefix (reviewed C5 repair contract); Linux hosts only
            repaired.append(str(path))
        else:
            broken.append(f"{path} (dry-run: '{{}}'-prefix repair applies)")
    if repaired:
        detail = f"repaired {{}}-prefixed config(s): {repaired}"
        if broken:
            detail += f"; still broken (needs card): {broken}"
        return CheckResult("C5", "FIXED", detail, {"repaired": repaired, "broken": broken})
    if broken:
        return CheckResult("C5", "REPORT", f"unparseable config(s) needing a human: {broken}", {"broken": broken})
    return CheckResult("C5", "PASS", f"all {len(config_paths)} profile config(s) parse")


def check_c6_failed_units(ctx: Context) -> CheckResult:
    proc = ctx.run(["systemctl", "--user", "list-units", "--state=failed", "--no-legend", "--plain"], timeout=15)
    units = [line.split()[0] for line in (proc.stdout or "").splitlines() if line.strip()]
    if not units:
        return CheckResult("C6", "PASS", "no failed user units")
    resettable = []
    for unit in units:
        if not unit.startswith("hermes-"):
            continue
        active = ctx.run(["systemctl", "--user", "show", unit, "-p", "ActiveState", "--value"], timeout=10)
        if (active.stdout or "").strip() == "inactive":
            resettable.append(unit)
    if resettable and ctx.mutates("C6", gated=False):
        proc = ctx.run(["systemctl", "--user", "reset-failed", *resettable], timeout=15)
        if proc.returncode == 0:
            units = [unit for unit in units if unit not in resettable]
            if not units:
                return CheckResult("C6", "FIXED", f"reset-failed {resettable}", {"reset": resettable})
    detail = f"failed units: {units}" + (f"; reset-failed applies to {resettable}" if resettable else "")
    return CheckResult("C6", "REPORT", detail, {"units": units, "resettable": resettable})


_SPAM_PREFIX_RE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d[,.]?\d* (?:WARNING|ERROR) ")


def check_c7_log_spam(ctx: Context) -> CheckResult:
    since = ctx.now - timedelta(minutes=5)
    argv = ["journalctl", "--user", "-u", "hermes-gateway", "--no-pager", "-o", "json",
            "--since", since.strftime("%Y-%m-%d %H:%M:%S UTC")]
    proc = ctx.run(argv, timeout=30)
    counts: dict[str, int] = {}
    first: dict[str, str] = {}
    for line in (proc.stdout or "").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        text = _SPAM_PREFIX_RE.sub("", message_text(entry))
        if "WARNING" not in message_text(entry):
            continue
        counts[text] = counts.get(text, 0) + 1
        first.setdefault(text, message_text(entry))
    for text, count in sorted(counts.items(), key=lambda item: -item[1]):
        if count > SPAM_THRESHOLD:
            return CheckResult("C7", "REPORT", f"log spam x{count}/5min: {first[text][:160]} (C5 is usually the cause)",
                               {"count": count, "line": first[text]})
    return CheckResult("C7", "PASS", "no repeated WARNING above threshold in last 5 min")


def check_c8_db_integrity(ctx: Context) -> CheckResult:
    targets: list[Path] = [ctx.home / "state.db", ctx.home / "lcm.db"]
    targets += [entry["db"] for entry in iter_kanban_dbs(ctx.home)]
    targets += sorted(profiles_root(ctx.home).glob("*/state.db"))
    problems: list[str] = []
    large: list[str] = []
    seen: set[str] = set()
    for path in targets:
        if not path.is_file() or str(path) in seen:
            continue
        seen.add(str(path))
        verdict = "not ok"
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            if path.stat().st_size > C8_SIZE_LIMIT_BYTES:
                # 'PRAGMA quick_check(N)' bounds ERRORS, not scan cost: a full
                # quick_check of a multi-GB live DB is minutes of I/O storming
                # the running gateway. For oversized DBs verify open + schema
                # readability (catches bad headers/truncation) and say so.
                con.execute("select count(*) from sqlite_master").fetchone()
                con.close()
                verdict = "ok"
                large.append(f"{path} ({path.stat().st_size // (1024 * 1024)} MiB: schema-only)")
            else:
                verdict = str(con.execute("PRAGMA quick_check").fetchone()[0])
                con.close()
        except sqlite3.Error as exc:
            verdict = f"unreadable: {exc}"
        if not verdict.startswith("ok"):
            problems.append(f"{path}: {verdict}")
        wal = Path(str(path) + "-wal")
        if wal.exists() and wal.stat().st_size > WAL_REPORT_BYTES:
            problems.append(f"{wal}: uncheckpointed WAL {wal.stat().st_size // (1024*1024)} MiB (not checkpointed; live DB)")
    if problems:
        return CheckResult("C8", "REPORT", "; ".join(problems)[:500], {"problems": problems})
    detail = f"quick_check ok on {len(seen)} database(s)"
    if large:
        detail += f"; schema-only (>{C8_SIZE_LIMIT_BYTES // (1024 * 1024)} MiB): {large}"
    return CheckResult("C8", "PASS", detail, {"schema_only_large": large})


def check_c9_webhook_health(ctx: Context) -> CheckResult:
    try:
        payload = ctx.health_fetch(WEBHOOK_HEALTH_URL)
    except Exception as exc:  # health: allow BLE001 -- a failed webhook probe becomes a REPORT finding naming the error; the sweep must not die on one probe
        return CheckResult("C9", "REPORT", f"webhook listener down/unreachable: {exc} (card t_49f28426)")
    if payload.get("status") == "ok":
        return CheckResult("C9", "PASS", "webhook listener ok")
    return CheckResult("C9", "REPORT", f"webhook health unexpected: {payload} (card t_49f28426)")


def check_c10_missed_cron(ctx: Context) -> CheckResult:
    if ctx.death_ts is None or ctx.gateway["start_ts"] is None:
        return CheckResult("C10", "SKIP", "no death/restart window to scan")
    payloads = [(ctx.home / "cron" / "jobs.json", "default", ctx.home / "config.yaml")]
    # Label = the PROFILE name (round-2 finding C: parent.parent.parent.name
    # is the literal 'profiles' for profiles/<name>/cron/jobs.json), and each
    # payload carries ITS OWN config.yaml so the inherited zone is the right
    # profile's (round-2 finding A: profiles run different zones).
    payloads += [(path, path.parent.parent.name, path.parent.parent / "config.yaml")
                 for path in sorted(profiles_root(ctx.home).glob("*/cron/jobs.json"))]
    missed: list[str] = []
    for path, owner, profile_cfg in payloads:
        try:
            ids = missed_cron_jobs(json.loads(path.read_text()), ctx.death_ts,  # windows-footgun: ok — jobs.json is UTF-8 JSON written by Hermes on Linux hosts
                                   ctx.gateway["start_ts"], profile_config=profile_cfg)
        except (OSError, ValueError):
            continue
        missed += [f"{owner}:{job_id}" for job_id in ids]
    if missed:
        return CheckResult("C10", "REPORT", f"jobs that should have fired during the outage: {missed}",
                           {"missed": missed})
    return CheckResult("C10", "PASS", "no cron jobs missed inside the outage window")


def check_c11_disk(ctx: Context) -> CheckResult:
    stats = os.statvfs("/")
    free_pct = stats.f_bavail / stats.f_blocks * 100 if stats.f_blocks else 100.0
    if free_pct < DISK_FREE_REPORT_PCT:
        return CheckResult("C11", "REPORT", f"root filesystem at {100 - free_pct:.1f}% used ({free_pct:.1f}% free)")
    return CheckResult("C11", "PASS", f"{free_pct:.1f}% free on /")


def check_c12_scratch_litter(ctx: Context) -> CheckResult:
    if ctx.death_ts is None:
        return CheckResult("C12", "SKIP", "no death timestamp")
    lo = (ctx.death_ts - timedelta(minutes=10)).timestamp()
    hi = (ctx.death_ts + timedelta(minutes=2)).timestamp()
    total = 0
    for scratch in profiles_root(ctx.home).glob("*/cache/scratch"):
        for path in scratch.rglob("*"):
            try:
                stat_result = path.stat()
            except OSError:
                continue
            if path.is_file() and lo <= stat_result.st_mtime <= hi:
                total += stat_result.st_size
    if total > SCRATCH_REPORT_BYTES:
        return CheckResult("C12", "REPORT", f"scratch files written around the death total "
                                            f"{total // (1024 * 1024)} MiB (never auto-deleted)")
    return CheckResult("C12", "PASS", f"scratch litter around the death: {total // 1024} KiB")


CHECKS: list[tuple[str, str, Callable[[Context], CheckResult]]] = [
    ("C2", "orphan kanban workers", check_c2_orphan_workers),
    ("C3", "zombie sweep", check_c3_zombies),
    ("C4", "stale kanban claims", check_c4_stale_claims),
    ("C5", "profile config YAML", check_c5_profile_configs),
    ("C6", "failed user units", check_c6_failed_units),
    ("C7", "log-spam watchdog", check_c7_log_spam),
    ("C8", "database integrity", check_c8_db_integrity),
    ("C9", "webhook listener", check_c9_webhook_health),
    ("C10", "missed cron jobs", check_c10_missed_cron),
    ("C11", "disk headroom", check_c11_disk),
    ("C12", "scratch litter", check_c12_scratch_litter),
]


# --------------------------------------------------------------------- main


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="gateway_crash_cleanup", description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--detect-only", action="store_true", help="classify the last gateway death only")
    mode.add_argument("--dry-run", action="store_true", help="preview every check (default)")
    mode.add_argument("--run", action="store_true", help="perform SAFE mutations (GATED need --only)")
    parser.add_argument("--report", metavar="PATH", help="write the JSON evidence dump here")
    parser.add_argument("--max-age-min", type=int, default=60, help="act only on hard deaths younger than this")
    parser.add_argument("--lookback-hours", type=int, default=24, help="journal window before the current start")
    parser.add_argument("--only", default="", help="comma-separated GATED check ids to allow with --run (e.g. C2)")
    parser.add_argument("--unit", default="hermes-gateway", help="systemd user unit of the gateway")
    return parser.parse_args(argv)


def run_checks(ctx: Context) -> list[CheckResult]:
    results: list[CheckResult] = [CheckResult("C1", "PASS",
                                 f"hard kill: blast={ctx.incident['blast']} processes, "
                                 f"NRestarts={ctx.gateway['n_restarts']}", dict(ctx.incident))]
    for check_id, _name, fn in CHECKS:
        try:
            results.append(fn(ctx))
        except Exception as exc:  # health: allow BLE001 -- a failed probe is a report, not a crash of the sweep (per-check isolation, reviewed)
            results.append(CheckResult(check_id, "REPORT", f"check errored: {type(exc).__name__}: {exc}"))
    return results


def emit(results: list[CheckResult], report_path: Path | None, state_dir: Path, payload: dict) -> None:
    for result in results:
        print(f"[{result.check_id}] {result.status}: {result.detail}")
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(payload, indent=1, default=str) + "\n")  # windows-footgun: ok — UTF-8 JSON report written by this Linux-only tool
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "gateway-crash-cleanup.log.jsonl").open("a") as log_handle:
        log_handle.write(json.dumps(payload, default=str) + "\n")


def main(argv: list[str] | None = None, run: Callable = subprocess_run,
         now: datetime | None = None, home: Path | None = None) -> int:
    args = parse_args(argv)
    mode = "detect" if args.detect_only else "run" if args.run else "dry-run"
    only = frozenset(token.strip().upper() for token in args.only.split(",") if token.strip())
    home = home or Path(get_hermes_home())
    now = now or datetime.now(UTC)
    state_dir = home / "state"
    incident: dict = {}
    results: list[CheckResult] = []
    exit_code = EXIT_NOTHING

    try:
        gateway = query_gateway_state(run, args.unit)
    except (SystemdUnavailable, OSError) as exc:
        print(f"error: cannot query {args.unit}: {exc}")
        return EXIT_ERROR

    if gateway["start_ts"] is None:
        print("[C1] SKIP: unit has never started")
        return EXIT_NOTHING

    events = fetch_journal(run, args.unit,
                           gateway["start_ts"] - timedelta(hours=args.lookback_hours), gateway["start_ts"])
    death_class, blast, death_ts = classify_journal_events(
        [(parse_realtime_ts(entry), message_text(entry)) for entry in events])
    key = idempotence_key(gateway["pid"], gateway["start_raw"])
    age_min = (now - gateway["start_ts"]).total_seconds() / 60.0
    incident = {"class": death_class.value, "key": key, "pid": gateway["pid"],
                "start": gateway["start_raw"], "death_ts": death_ts.isoformat() if death_ts else None,
                "blast": blast, "age_min": round(age_min, 1)}

    if death_class in (DeathClass.NOTHING, DeathClass.GRACEFUL):
        print(f"[C1] PASS: no hard-kill death in window ({death_class.value})")
        return EXIT_NOTHING
    if death_class is DeathClass.OOM:
        if already_handled(load_last_record(state_dir), key):
            print(f"[C1] SKIP: OOM death {key} already handled")
            return EXIT_NOTHING
        print("[C1] REPORT: gateway died to the kernel OOM killer — file the OOM card class, not this cleanup")
        emit([CheckResult("C1", "REPORT", "oom-kill death; different card class", incident)],
             Path(args.report) if args.report else None, state_dir,
             {"ts": now.isoformat(), "mode": mode, "incident": incident, "checks": []})
        return EXIT_REPORTS

    # HARD death from here on.
    if mode != "detect" and age_min > args.max_age_min:
        print(f"[C1] SKIP: hard kill was {age_min:.0f} min ago > --max-age-min={args.max_age_min}; not acting")
        return EXIT_NOTHING
    if mode != "detect" and already_handled(load_last_record(state_dir), key):
        print(f"[C1] SKIP: incident {key} already handled (idempotence file)")
        return EXIT_NOTHING

    if mode == "detect":
        print(f"[C1] PASS: hard kill {age_min:.0f} min ago, blast={blast} processes "
              f"(fresh={age_min <= args.max_age_min})")
        return EXIT_OK if age_min <= args.max_age_min else EXIT_NOTHING

    ctx = Context(mode=mode, only=only, run=run, home=home, now=now, gateway=gateway,
                  death_ts=death_ts, incident=incident)
    results = run_checks(ctx)
    exit_code = EXIT_REPORTS if any(result.status == "REPORT" for result in results) else EXIT_OK
    if mode == "run":
        save_last_record(state_dir, {"key": key, "handled_at": now.isoformat(), "exit": exit_code})
    emit(results, Path(args.report) if args.report else None, state_dir,
         {"ts": now.isoformat(), "mode": mode, "incident": incident,
          "exit": exit_code, "checks": [vars(result) for result in results]})
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
