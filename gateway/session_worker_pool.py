"""Warm worker pool: idle, profile-bound managed-worker spares so a session starts from a
ready process instead of a cold boot (t_28a431d3, Evan's ruling 2026-12-12).

One pool per gateway process, keyed by profile home. A spare is single-use: ``take`` hands it
out exactly once and it is gone from the pool forever; the worker itself exits at the end of
that one turn (the cold worker's one-shot exit unchanged). A fresh spare is created to refill.

A spare is only ever handed to a session whose frozen worker config equals — canonical JSON
content equality — the config it warmed and bound with. On any drift the spare stays in the
pool (or is dropped for the profile, not the session) and the session cold-spawns on today's
path. Spares NEVER cross profiles: cross-profile reuse is the known store-leak class, and the
worker process itself re-checks both profile and config at assignment and exits instead of
rebinding (agent/warm_worker.py).

Lifecycle legs (all four, per the card):
- spawn: warm at gateway start for configured profiles; a cold spawn of a configured profile
  (a take miss) schedules warming for the next session; refills ``refill_after_seconds`` after
  every take, capped at ``spares_per_profile`` per profile and ``max_total_mb`` pool-wide.
- use: ``take`` pops one live spare; the spare is consumed by that session, never returned.
- profile deleted: the sweeper drops every spare whose home directory is gone (and
  ``close_profile`` kills a profile's spares on unserve/stop, which is also the delete path's
  runtime teardown).
- gateway stop / update: ``stop`` drains every spare with ``warm-quit`` (exit 0) and falls
  back to the standard close only if a spare ignores it — the exit-130 signal-death class
  from the archived incident cards must not come back.

Config lives in the LAUNCH profile's gateway config (the pool is one process-wide budget):

    gateway:
      warm_workers:
        enabled: true
        profiles: [ops, principal-engineer]   # profile names under the profiles root
        spares_per_profile: 2
        idle_seconds: 3600        # a spare idler past this is drained; it re-warms on demand
        max_total_mb: 9200        # hard ceiling: sum of live spare RSS may never pass it
        refill_after_seconds: 2
        sweep_seconds: 30
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

from agent.managed_worker import encode_frame, read_frame
from agent.warm_worker import config_sha
from gateway.session_managed_worker import WORKER_POPEN, _worker_env

logger = logging.getLogger(__name__)

# Every number is a knob above; these defaults keep an unconfigured gateway byte-identical to
# today (enabled=False). spares_per_profile is capped so a fat knob cannot overrun the box
# before the RSS ceiling is even read.
DEFAULTS = {'enabled': False, 'profiles': (), 'spares_per_profile': 2, 'idle_seconds': 3600.0,
            'max_total_mb': 9200, 'refill_after_seconds': 2.0, 'sweep_seconds': 30.0,
            'ready_seconds': 120.0, 'max_spares_per_profile_cap': 4}
# Warm-spare idle memory estimate for the pre-spawn budget check (fleet box measurement,
# 2026-12-12: cold-started managed workers settled at 420-460 MB RSS). The ceiling itself is
# always enforced against LIVE RSS of running spares; this number only prices the one spare
# about to spawn, before it has an RSS to read.
ESTIMATE_MB = 470
HELLO_DEADLINE_SECONDS = 60.0
RETIRE_WAIT_SECONDS = 5.0


def warm_binding_config(home: Path) -> dict:
    """The config a WARM spare binds: byte-for-byte (canonical JSON) what ``_worker_config``
    hands a fresh default-route session of this profile right now.

    Why the raw file read is the right snapshot: session.create freezes ``present_sections``
    of the profile config with secret VALUES moved to the private store, and the worker frame
    hydrates them back before sending. Extract-then-restore is content-preserving, so the
    frame content equals ``present_sections`` of the raw file read now (the same scalar-model
    normalization included), plus the live ``command_allowlist`` override ``_worker_config``
    applies. If the profile config moves between warm and create, the canonical digests
    disagree and the session cold-spawns instead — the compare, not this function, decides."""
    from gateway.run import _load_gateway_config
    from gateway.session_policy import present_sections
    config = present_sections(json.loads(json.dumps(_load_gateway_config(Path(home) / 'config.yaml'))))
    home = Path(home)
    if home.is_absolute():
        live = _load_gateway_config(home / 'config.yaml')
        config.pop('command_allowlist', None)
        if live.get('command_allowlist') is not None:
            config['command_allowlist'] = live['command_allowlist']
    return config


def _rss_mb(pid: int) -> float:
    """Resident set of one pid from /proc (kB→MB); 0.0 when the process is already gone.
    RSS (not PSS) is the deliberate unit: the pool's ceiling guards what the kernel must keep
    resident per process, and shared pages between two spares of one profile are few."""
    try:
        with open(f'/proc/{pid}/status', encoding='ascii') as handle:
            for line in handle:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError):
        pass
    return 0.0


def _read_frame_deadline(stream, seconds: float):
    """read_frame with a wall deadline: a spare silent past it is treated as dead (the warm
    worker sends hello immediately and warm-ready once its imports land)."""
    box: list = []

    def _reader():
        try:
            box.append(read_frame(stream))
        except BaseException as exc:  # health: allow BLE001 -- relayed to the caller unchanged
            box.append(exc)

    # HX012 advisory taken on purpose: a bare Thread starts with CLEAN context vars, which is
    # exactly right here — the reader serves whichever spare is handshaking, and inheriting a
    # caller's profile scope (spawn_context_thread) could leak one profile's context into the
    # read of another's spawn (the store-leak class this pool exists to prevent).
    thread = threading.Thread(target=_reader, name='warm-spare-read', daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        raise TimeoutError('warm_spare_frame_timeout')
    item = box[0]
    if isinstance(item, BaseException):
        raise item
    return item


class WarmSpare:
    """One idle spare: the Popen handle, the identity frames the pool consumed warming it, and
    the binding it may never be re-bound from. Single-use by construction: ``taken`` flips once
    and the pool drops the object at take."""

    def __init__(self, process, home: str, config_json: str, sha: str, hello: dict, log_path,
                 worker=None):
        self.process = process
        self.home = home
        self.config_json = config_json
        self.config_sha = sha
        self.hello = hello
        self.log_path = log_path
        # Owner-side handle created WITH the process: a warm spare idles holding a stderr pipe,
        # and a full pipe blocks the child's writes. Draining from the first moment (into the
        # profile's bounded managed-worker log) is the only shape that cannot stall the spare
        # mid-import while nobody is watching. The take path inherits this handle — one reader
        # per pipe, and the sink's scrub lambda keeps reading ``secrets`` after the session
        # extends it with the assignment's api_key.
        self.worker = worker
        self.warmed_at = time.monotonic()
        self.taken = False

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def live_pid(self) -> int:
        """The interpreter's own pid as it self-reported in hello — under a scoped
        spawn ``process.pid`` is the ``systemd-run`` wrapper (a trampoline), and RSS
        budgeting must read the real spare. Falls back to the handle for fakes that
        report no usable pid."""
        pid = self.hello.get("pid")
        return pid if isinstance(pid, int) and pid > 0 else self.process.pid

    def alive(self) -> bool:
        return self.process.poll() is None


class WarmWorkerPool:
    def __init__(self, settings: dict, launch_home: Path, spawn=subprocess.Popen):
        self._settings = settings
        self._launch_home = Path(launch_home)
        self._spawn = spawn  # injectable for tests
        self._lock = threading.Lock()
        self._spares: dict[str, list[WarmSpare]] = {}
        self._homes = {}  # profile name -> absolute home str, resolved once (stale names skipped)
        self._demand_at: dict[str, float] = {}
        # Bookkeeping only (nothing reads it back): bounded so a gateway that lives for weeks
        # and takes a session an hour does not grow one dead threading.Timer per schedule.
        # maxlen covers every in-flight timer any legitimate config can stage at once
        # (profiles x spares-per-profile from start(), plus staggered refills).
        self._timers: deque[threading.Timer] = deque(maxlen=256)
        self._stop = threading.Event()
        self._sweeper: threading.Thread | None = None
        self._warm_failures: dict[str, int] = {}

    # ---- configuration ---------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return bool(self._settings['enabled'])

    def _resolve_homes(self):
        """(Re)map configured names to homes that exist right now. Rebuilt whole, so a home
        deleted (or a name dropped from the config) since the last pass falls OUT of the map —
        that absence is the sweeper's eviction signal. A profile created after the gateway
        started appears on the next sweep; nobody has to restart anything."""
        from hermes_cli.profiles import _get_profiles_root
        root = _get_profiles_root()
        resolved = {}
        for name in self._settings['profiles']:
            if not isinstance(name, str) or not name or Path(name).name != name:
                logger.warning('warm_workers: ignoring malformed profile entry %r', name)
                continue
            home = root / name
            if home.is_dir():
                resolved[str(home)] = name
            elif str(home) not in getattr(self, '_missing_warned', ()):
                self._missing_warned = getattr(self, '_missing_warned', set()) | {str(home)}
                logger.warning('warm_workers: profile %s has no home at %s; skipping', name, home)
        self._homes = resolved

    def configured_for(self, home: str) -> bool:
        return self.enabled and str(home) in self._homes

    # ---- warm ------------------------------------------------------------------------

    def start(self):
        if not self.enabled:
            return
        self._resolve_homes()
        if not self._homes:
            logger.warning('warm_workers: enabled but no listed profile home exists; pool idle')
            return
        stagger = 0.0
        for home in self._homes:
            for _ in range(int(self._settings['spares_per_profile'])):
                self._schedule(home, delay=stagger)
                stagger += 1.0  # flatten the boot import stampede, one spawn per second
        # HX012 advisory taken on purpose: the sweeper serves every profile at once; a bare
        # Thread keeps it out of any single profile's context (see _read_frame_deadline).
        self._sweeper = threading.Thread(target=self._sweep_loop, name='warm-pool-sweeper', daemon=True)
        self._sweeper.start()
        logger.info('warm worker pool: warming %d profile(s): %s',
                    len(self._homes), ', '.join(sorted(self._homes.values())))

    def _schedule(self, home: str, delay: float):
        timer = threading.Timer(delay, self._warm_one, args=(home,))
        timer.daemon = True
        self._timers.append(timer)
        timer.start()

    def note_demand(self, home: str):
        """A cold spawn of a configured profile (a take miss): the pool could not serve this
        session; warm spares for the next ones."""
        home = str(home)
        if not self.configured_for(home):
            return
        self._demand_at[home] = time.monotonic()
        with self._lock:
            have = len([s for s in self._spares.get(home, []) if s.alive()])
        if have < int(self._settings['spares_per_profile']):
            self._schedule(home, delay=float(self._settings['refill_after_seconds']))

    def _warm_one(self, home: str):
        home_path = Path(home)
        try:
            with self._lock:
                if not self.configured_for(home) or self._stop.is_set():
                    return
                if self._warm_failures.get(home, 0) >= 2:
                    logger.warning('warm worker pool: profile %s failed to warm twice; holding cold until the '
                                   'next demand (check its managed-worker log)', self._homes.get(home), )
                    self._warm_failures.pop(home, None)
                    return
                live = [s for s in self._spares.get(home, []) if s.alive()]
                for dead in [s for s in self._spares.get(home, []) if not s.alive()]:
                    self._spares[home].remove(dead)
                if len(live) >= int(self._settings['spares_per_profile']):
                    return
                used = sum(_rss_mb(s.live_pid) for spares in self._spares.values() for s in spares if s.alive())
                if used + ESTIMATE_MB > float(self._settings['max_total_mb']):
                    logger.info('warm worker pool: at budget (%.0f MB live, cap %s MB); not warming another '
                                'spare for %s yet', used, self._settings['max_total_mb'], self._homes.get(home))
                    return
            spare = self._warm_spawn(home_path)
        except Exception as exc:  # health: allow BLE001 -- a warm failure must never surface anywhere
            logger.warning('warm worker pool: spare for %s failed to warm (%s); the next cold spawn retries',
                           home_path, exc)
            with self._lock:
                self._warm_failures[home] = self._warm_failures.get(home, 0) + 1
            return
        with self._lock:
            self._spares.setdefault(home, []).append(spare)
            self._warm_failures.pop(home, None)
        logger.info('warm worker pool: spare ready for %s (pid %s, %.1f MB)',
                    self._homes.get(home), spare.live_pid, _rss_mb(spare.live_pid))

    def _warm_spawn(self, home_path: Path) -> WarmSpare:
        from gateway.session_managed_worker_log import worker_log_path
        config_json = json.dumps(warm_binding_config(home_path))
        sha = config_sha(json.loads(config_json))
        from tools.process_registry_cgroup import op_daemon_guard_env
        # profile scope or None (launch inherit); the op guard is a no-op unless opted in
        env = op_daemon_guard_env(_worker_env(SimpleNamespace(profile_id=home_path)))
        from hermes_cli._startup_fast import project_root_str
        cwd = project_root_str()  # the checkout the gateway itself runs from, per the lint
        log_path = worker_log_path(home_path)
        # t_7ecb3de3: a warm spare and every sidecar it spawns (MCP node servers, chrome,
        # pyright) leave the gateway's cgroup through the same scoped path cron/kanban
        # workers use, so the gateway's CPUWeight=200 actually protects its event loop
        # from them. The handle we get back is then the systemd-run trampoline -- the
        # hello frame still carries the real interpreter's pid (live_pid), and every
        # pipe passes through the wrapper unchanged (the kanban worker client has run
        # behind this exact wrapper for months). Degrades to today's direct spawn on
        # hosts without a user bus: chat never breaks over cgroup plumbing.
        from gateway.session_worker_spawn import register_scoped_process, scoped_session_command
        argv, unit = scoped_session_command(
            [sys.executable, '-m', 'agent.warm_worker', '--home', str(home_path)],
            f"{home_path.name}-warm")
        process = self._spawn(argv,
                              cwd=str(cwd), stdin=subprocess.PIPE, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL if log_path is None else subprocess.PIPE, **WORKER_POPEN)
        register_scoped_process(unit, process)
        try:
            hello = _read_frame_deadline(process.stdout, HELLO_DEADLINE_SECONDS)
            if set(hello) != {'type', 'pid', 'birth', 'ancestors'} or hello['type'] != 'hello':
                raise ValueError('warm_spare_hello_invalid')
            process.stdin.write(encode_frame({'type': 'warm-init', 'home': str(home_path),
                                              'config_json': config_json}))
            process.stdin.flush()
            ready = _read_frame_deadline(process.stdout, float(self._settings['ready_seconds']))
            if (set(ready) != {'type', 'pid', 'config_sha', 'imports_s'} or ready['type'] != 'warm-ready'
                    or ready['pid'] != hello['pid'] or ready['config_sha'] != sha):
                raise ValueError('warm_spare_ready_mismatch')
        except BaseException:
            self._retire_process(process)  # a half-warm process is a dead process
            raise
        spare = WarmSpare(process, str(home_path), config_json, sha, hello, log_path)
        if log_path is not None:
            from gateway.session_managed_worker import ManagedWorker
            spare.worker = ManagedWorker(process)
            spare.worker.drain_stderr(log_path)
        return spare

    # ---- use -------------------------------------------------------------------------

    def take(self, home: str):
        """Hand the next session this profile's oldest live spare, or None. Single-use: the
        spare leaves the pool here forever; the session ends it and ``note_demand`` refills."""
        home = str(home)
        if not self.configured_for(home):
            return None
        self._demand_at[home] = time.monotonic()
        with self._lock:
            spares = self._spares.get(home) or []
            spare = next((s for s in spares if s.alive()), None)
            if spare is None:
                self._schedule(home, delay=float(self._settings['refill_after_seconds']))
                return None
            spares.remove(spare)
            spare.taken = True
            if len([s for s in spares if s.alive()]) < int(self._settings['spares_per_profile']):
                self._schedule(home, delay=float(self._settings['refill_after_seconds']))
        logger.info('warm worker pool: spare pid %s handed to the session for %s (single-use)',
                    spare.pid, self._homes.get(home, home))
        return spare

    # ---- teardown / lifecycle --------------------------------------------------------

    def close_profile(self, home):
        """One profile leaves the runtime (unserve, stop, delete): its spares die. Warm spares
        hold no session and owe no settlement, so draining them is bounded and silent."""
        home = str(home)
        with self._lock:
            spares, self._spares[home] = self._spares.get(home, []), []
        for spare in spares:
            self._retire(spare, 'profile left the runtime')

    def stop(self):
        """Gateway stop / `hermes update` seam: every spare drains on ``warm-quit`` (its main
        returns 0 — never a signal death), with the standard close as the bounded fallback."""
        self._stop.set()
        with self._lock:
            all_spares = [s for spares in self._spares.values() for s in spares]
            self._spares.clear()
        for spare in all_spares:
            self._retire(spare, 'gateway stopping')

    def _retire(self, spare: WarmSpare, reason: str):
        logger.info('warm worker pool: retiring spare pid %s (%s)', spare.pid, reason)
        self._retire_process(spare.process, drain=True, worker=spare.worker)

    def _retire_process(self, process, drain: bool = False, worker=None):
        """warm-quit first (clean exit 0); ManagedWorker.close only if it is still alive after
        the grace window. The 5s wait matches close()'s own grace, then close() signals.
        The spare's own handle (when it has one) is closed, never a fresh one: two readers on
        one stderr pipe would race the warm drain thread."""
        if drain or process.poll() is None:
            try:
                process.stdin.write(encode_frame({'type': 'warm-quit'}))
                process.stdin.flush()
                self._await_grace(process)
            except OSError:
                pass  # pipe already closed: the process is gone or going
        if worker is None:
            from gateway.session_managed_worker import ManagedWorker
            worker = ManagedWorker(process)
        # The bounded fallback: after the grace it normally sees a dead process and only
        # tears down the handle; it signals (worker's own group, WORKER_POPEN) a spare that
        # ignored warm-quit past the grace.
        worker.close()

    @staticmethod
    def _await_grace(process) -> None:
        """Wait out ``RETIRE_WAIT_SECONDS`` for a warm-quit'd spare to actually exit.
        A real child needs real time after READING the frame — wake from a blocked read,
        unwind main(), shut the interpreter down — and close() SIGTERMs the instant it sees
        ``poll()`` None. Skipping this wait makes every retire a signal death (exit -15):
        the archived signal-death class at the gateway stop/update seam, back through the
        side door. Poll (not ``wait(timeout=)``) so any handle that reports state through
        poll() gets the same grace. On expiry we return; close() below owns the fallback."""
        deadline = time.monotonic() + float(RETIRE_WAIT_SECONDS)
        while process.poll() is None:
            if time.monotonic() >= deadline:
                return
            time.sleep(0.05)

    # ---- sweeper -----------------------------------------------------------------------

    def _sweep_loop(self):
        while not self._stop.wait(float(self._settings['sweep_seconds'])):
            try:
                self.sweep()
            except Exception as exc:  # health: allow BLE001 -- the sweeper outlives every one-off fault
                logger.warning('warm worker pool: sweep failed: %s', exc)

    def sweep(self):
        """Reap: dead spares, spares whose profile home is gone or whose name left the config
        list (the delete path's proof leg — `hermes profile delete` removes the home; the spare
        must follow), and idle spares past ``idle_seconds`` (low-demand profiles stop paying
        their memory). Also follows the box the other way: a profile CREATED since the last
        sweep gets its spares here, no restart needed."""
        now = time.monotonic()
        idle_seconds = float(self._settings['idle_seconds'])
        before = dict(self._homes)
        self._resolve_homes()
        new_homes = [home for home in self._homes if home not in before]
        homes = set(self._homes)
        with self._lock:
            evicted = []
            for home, spares in list(self._spares.items()):
                for spare in list(spares):
                    if not spare.alive():
                        spares.remove(spare)
                        continue
                    if home not in homes or not Path(home).is_dir():
                        spares.remove(spare)
                        evicted.append((spare, 'profile left the warm list (deleted?)'))
                    elif now - spare.warmed_at > idle_seconds:
                        spares.remove(spare)
                        evicted.append((spare, 'idle past warm_workers.idle_seconds'))
        for spare, reason in evicted:
            self._retire(spare, reason)
            home = spare.home
            if reason.startswith('idle') and now - self._demand_at.get(home, 0.0) < idle_seconds:
                self._schedule(home, delay=float(self._settings['refill_after_seconds']))
        for home in new_homes:  # created after the gateway started: warm on sight
            self._schedule(home, delay=0.0)


# ---- module surface (one pool per gateway process) -----------------------------------------

_pool: WarmWorkerPool | None = None
_pool_lock = threading.Lock()


def pool_settings(launch_home: Path) -> dict | None:
    """``gateway.warm_workers`` as a validated dict, or None when absent / disabled / malformed
    (a malformed block disables the pool loudly; it never half-arms)."""
    from gateway.run import _load_gateway_config
    raw = _load_gateway_config(Path(launch_home) / 'config.yaml').get('gateway', {}).get('warm_workers')
    if not isinstance(raw, dict) or raw.get('enabled') is not True:
        return None
    settings = dict(DEFAULTS)
    settings.update(raw)
    problems = []
    if not isinstance(settings['profiles'], list) or not settings['profiles']:
        problems.append('profiles must be a non-empty list')
    spares = settings['spares_per_profile']
    if not isinstance(spares, int) or isinstance(spares, bool) or not 1 <= spares <= DEFAULTS['max_spares_per_profile_cap']:
        problems.append(f'spares_per_profile must be an integer 1..{DEFAULTS["max_spares_per_profile_cap"]}')
    for number in ('idle_seconds', 'refill_after_seconds', 'sweep_seconds', 'ready_seconds'):
        if not isinstance(settings[number], (int, float)) or isinstance(settings[number], bool) or settings[number] <= 0:
            problems.append(f'{number} must be a positive number')
    if not isinstance(settings['max_total_mb'], (int, float)) or settings['max_total_mb'] <= 0:
        problems.append('max_total_mb must be positive')
    if problems:
        logger.error('warm worker pool: gateway.warm_workers is invalid (%s); pool DISABLED', '; '.join(problems))
        return None
    settings['enabled'] = True
    return settings


def configure_pool(launch_home: Path) -> WarmWorkerPool | None:
    """Build and start the process pool from the launch profile's config. Called once at
    gateway start; a no-op (and None) for every unconfigured gateway."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            return _pool
        settings = pool_settings(Path(launch_home))
        if settings is None:
            return None
        _pool = WarmWorkerPool(settings, launch_home)
        _pool.start()
        return _pool


def current_pool() -> WarmWorkerPool | None:
    return _pool


def take_warm_spare(authority, policy) -> WarmSpare | None:
    """The take gate: only a pool, only this profile, only an ordinary (non-bypass) policy,
    and only while the session's frozen worker config still equals the spare's binding. A miss
    is not a failure — the session cold-spawns on today's path and the miss itself warms the
    pool for the next session. A bypass session is never served by a spare: its binding is a
    different policy class, not a config value."""
    pool = current_pool()
    if pool is None or policy is None or policy.safe_mode or policy.ignore_user_config:
        logger.info('warm worker pool: take refused before the gate (pool=%s policy=%s bypass=%s)',
                    pool is not None, policy is not None,
                    bool(policy and (policy.safe_mode or policy.ignore_user_config)))
        return None
    home = str(authority.profile_id)
    if not pool.configured_for(home):
        logger.info('warm worker pool: take refused, %s is not a served home (%s)',
                    home, sorted(pool._homes))
        return None
    spare = pool.take(home)
    if spare is None:
        return None
    try:
        from gateway.session_managed_worker import _worker_config
        if config_sha(_worker_config(authority, policy)) != spare.config_sha:
            # The profile config moved between warm and this session's frozen read (or the
            # session picked a route the warm binding does not carry). Keep the spare IN the
            # pool for the next session; this one cold-spawns. (Config drift makes a spare
            # permanently missy until it is evicted idle — accepted: correctness first.)
            logger.info('warm worker pool: spare for %s missed (config drift); cold path this turn', home)
            with pool._lock:
                pool._spares.setdefault(home, []).append(spare)
            return None
    except Exception as exc:  # health: allow BLE001 -- any comparison doubt means: do not hand it out
        logger.warning('warm worker pool: spare for %s could not be verified (%s); discarding', home, exc)
        pool._retire(spare, 'binding check failed')
        return None
    return spare


def note_cold_spawn(authority) -> None:
    """A cold managed spawn happened for this profile: warm spares for the next sessions
    (the pool's 'warm on first demand' leg). Never raises into the turn."""
    pool = current_pool()
    if pool is not None:
        try:
            pool.note_demand(str(authority.profile_id))
        except Exception:  # health: allow BLE001 -- pool bookkeeping never rides the turn's outcome
            logger.debug('warm pool demand note failed', exc_info=True)


def close_warm_spares(profile_id) -> None:
    pool = current_pool()
    if pool is not None:
        pool.close_profile(str(profile_id))


def stop_warm_pool() -> None:
    """Gateway-wide stop: drain every spare. Idempotent; the pool object stays for tests."""
    pool = current_pool()
    if pool is not None:
        pool.stop()
