"""The warm worker pool (gateway/session_worker_pool.py, t_28a431d3): lifecycle contracts.

A fake warm child (pipes, real frame grammar, no heavy imports) keeps these fast and hermetic;
what they pin is the pool's behaviour, not the worker's (that is tests/agent/test_warm_worker.py):
single-use take with refill, the config-equality gate (a miss keeps the spare for the next
session), profile-home removal, the memory ceiling, the knob validation, and the warm-quit
drain on stop (never a signal death).
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import pytest

from agent.managed_worker import encode_frame, read_frame
from agent.warm_worker import config_sha
from gateway.session_worker_pool import (WarmWorkerPool, pool_settings, take_warm_spare,
                                         warm_binding_config)
from tests.waiting import wait_until

_next_pid = [999000]


class FakeWarmChild:
    """Speaks the warm grammar over real pipes: answers hello/warm-ready for whatever
    warm-init it is sent, records the frames it receives, exits clean on warm-quit.

    ``quit_latency`` is the time between READING warm-quit and being gone. A real
    interpreter needs milliseconds-to-seconds there (frame wake, main() unwind,
    interpreter shutdown), so the default is not zero: a retire path that signals
    without waiting out the grace must not be able to win this fake by luck.
    ``terminations`` counts signal attempts while alive — a clean drain shows zero."""

    def __init__(self, argv, quit_latency=0.05, **popen_kwargs):
        self.argv = argv
        self.quit_latency = float(quit_latency)
        self.terminations = 0
        _next_pid[0] += 1
        self.pid = _next_pid[0]
        self.returncode = None
        self.received = []
        self._dead = threading.Event()  # set the instant a signal lands: a real child is gone
        self._ir, self._iw = os.pipe()  # owner -> child
        self._or, self._ow = os.pipe()  # child -> owner
        self._er, self._ew = os.pipe()  # child stderr -> the pool's warm-time log drain
        self.stdin = os.fdopen(self._iw, 'wb')
        self.stdout = os.fdopen(self._or, 'rb')
        self.stderr = os.fdopen(self._er, 'rb')
        threading.Thread(target=self._serve, daemon=True).start()

    def _hang_up_stderr(self):
        # The child is gone: its stderr write end must reach EOF, or the pool's warm drain
        # thread sits in ManagedWorker.close()'s join(timeout=5) for every retired spare.
        try:
            os.close(self._ew)
        except OSError:
            pass

    def _serve(self):
        reader = os.fdopen(self._ir, 'rb')
        try:
            os.write(self._ow, encode_frame({'type': 'hello', 'pid': self.pid, 'birth': 1.0,
                                             'ancestors': [[self.pid, 1.0]]}))
            while True:
                frame = read_frame(reader)
                self.received.append(frame)
                if frame.get('type') == 'warm-init':
                    sha = config_sha(json.loads(frame['config_json']))
                    os.write(self._ow, encode_frame({'type': 'warm-ready', 'pid': self.pid,
                                                     'config_sha': sha, 'imports_s': 0.1}))
                elif frame.get('type') == 'warm-quit':
                    # Dying takes real time after the frame is read. If a signal lands
                    # during that window the child is gone with it: the -15 stands.
                    if not self._dead.wait(self.quit_latency):
                        self.returncode = 0
                    return
        except (EOFError, OSError, ValueError):
            self.returncode = 0 if self.returncode is None else self.returncode
        finally:
            self._hang_up_stderr()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode if self.returncode is not None else 0

    def terminate(self):
        self.terminations += 1
        if self.returncode is None:
            self.returncode = -15  # faithful: SIGTERM kills a live child mid-frame-read
            self._dead.set()

    def kill(self):
        self.terminate()


def _settings(**over):
    settings = {'enabled': True, 'profiles': ['alpha'], 'spares_per_profile': 2,
                'idle_seconds': 3600.0, 'max_total_mb': 9200, 'refill_after_seconds': 0.1,
                'sweep_seconds': 30.0, 'ready_seconds': 10.0, 'max_spares_per_profile_cap': 4}
    settings.update(over)
    return settings


def _pool(tmp_path, settings=None, spawn=None):
    home = tmp_path / 'alpha'
    home.mkdir(parents=True, exist_ok=True)
    (home / 'config.yaml').write_text(json.dumps({'model': {'default': 'm'}, 'plugins': {'enabled': []}}),
                                      encoding='utf-8')
    pool = WarmWorkerPool(settings or _settings(), tmp_path, spawn=spawn or (lambda argv, **kw: FakeWarmChild(argv, **kw)))
    pool._homes = {str(home): 'alpha'}
    return pool, home


@pytest.fixture(autouse=True)
def _profiles_root_is_tmp(tmp_path, monkeypatch):
    # sweep() re-resolves configured names against the profiles root every pass; in tests the
    # homes live under tmp_path, so the root follows them there.
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, '_get_profiles_root', lambda: tmp_path)


def _warm(pool, home, times=1):
    for _ in range(times):
        pool._warm_one(str(home))


def test_single_use_take_then_refill_never_reissues_a_spare(tmp_path):
    pool, home = _pool(tmp_path)
    _warm(pool, home, times=2)
    first, second = pool.take(str(home)), pool.take(str(home))
    assert first is not second and first.pid != second.pid
    assert pool.take(str(home)) is None  # empty: the session cold-spawns
    # both takes scheduled a refill; the pool replenishes without any new take
    assert wait_until(lambda: len([s for s in pool._spares[str(home)] if s.alive()]) >= 1,
                      timeout=5.0)
    third = pool.take(str(home))
    assert third is not None and third.pid not in {first.pid, second.pid}


def test_take_only_after_the_config_gate_and_never_for_bypass(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import gateway.session_worker_pool as pool_module
    pool, home = _pool(tmp_path)
    monkeypatch.setattr(pool_module, "_pool", pool)  # take_warm_spare resolves the process pool
    _warm(pool, home)
    spare_sha = pool._spares[str(home)][0].config_sha
    authority = SimpleNamespace(profile_id=home)

    class Policy:
        safe_mode = False
        ignore_user_config = False

        def __init__(self, config):
            self._config = config

        def config(self, _authority):
            return json.loads(json.dumps(self._config))

    # bypass sessions are not served by spares: the spare stays parked
    bypass = Policy({'a': 1})
    bypass.safe_mode = True
    assert take_warm_spare(authority, bypass) is None
    assert len(pool._spares[str(home)]) == 1
    # drifted config: miss, and the spare is NOT consumed (next matching session still gets it)
    assert take_warm_spare(authority, Policy({'drifted': True})) is None
    assert len(pool._spares[str(home)]) == 1
    # the exact warm binding passes the gate
    matching = Policy(json.loads(pool._spares[str(home)][0].config_json))
    taken = take_warm_spare(authority, matching)
    assert taken is not None and taken.config_sha == spare_sha
    assert pool._spares[str(home)] == []


def test_profile_home_removal_sweeps_its_spares(tmp_path):
    pool, home = _pool(tmp_path)
    _warm(pool, home)
    spare = pool._spares[str(home)][0]
    shutil.rmtree(home)
    pool.sweep()
    assert pool._spares[str(home)] == []
    assert wait_until(lambda: any(f.get('type') == 'warm-quit' for f in spare.process.received)
                      and spare.process.returncode == 0, timeout=3.0)  # drained, never signal-killed


def test_idle_cap_drains_low_demand_spares(tmp_path):
    pool, home = _pool(tmp_path, settings=_settings(idle_seconds=0.01, sweep_seconds=0.05))
    threading.Thread(target=pool._sweep_loop, daemon=True).start()  # start() normally owns this
    _warm(pool, home)
    spare = pool._spares[str(home)][0]
    assert wait_until(lambda: not pool._spares[str(home)], timeout=5.0)
    # the retire runs on the sweeper thread AFTER the list empties; the verdict follows the child
    assert wait_until(lambda: spare.process.returncode == 0, timeout=5.0)


def test_memory_ceiling_blocks_warming_over_budget(monkeypatch, tmp_path):
    import gateway.session_worker_pool as pool_module
    pool, home = _pool(tmp_path, settings=_settings(max_total_mb=5100))
    _warm(pool, home)  # the ceiling prices LIVE spare RSS: the first spare is free to warm
    monkeypatch.setattr(pool_module, '_rss_mb', lambda pid: 5000.0)  # that spare now reads fat
    _warm(pool, home)  # 5000 live + 470 estimate > 5100: no second spare
    assert len([s for s in pool._spares[str(home)] if s.alive()]) == 1


def test_stop_drains_every_spare_with_warm_quit(tmp_path):
    pool, home = _pool(tmp_path)
    _warm(pool, home, times=2)
    spares = list(pool._spares[str(home)])
    pool.stop()
    for spare in spares:
        # the fake child consumes warm-quit on its own thread: wait for the receipt, then verdict
        assert wait_until(lambda sp=spare: any(f.get('type') == 'warm-quit' for f in sp.process.received)
                          and sp.process.returncode == 0, timeout=3.0)


def test_stop_waits_out_the_grace_and_never_signals_a_slow_child(tmp_path):
    """Review round 1 (blocking): a real child needs real time AFTER reading warm-quit to
    shut down. The old retire SIGTERMs microseconds after the flush — poll() is still None,
    close() signals, and every spare dies -15 at every gateway stop/update seam: the exact
    signal-death class the card forbids. With a child that dies slowly, stop() must wait
    out the grace (RETIRE_WAIT_SECONDS) and hand close() an already-dead process:
    exit 0, zero signal attempts. No timing to wait for on the green path — _retire is
    synchronous, so one assert after stop() is the whole verdict."""
    pool, home = _pool(tmp_path, spawn=lambda argv, **kw: FakeWarmChild(argv, quit_latency=0.3, **kw))
    _warm(pool, home, times=2)
    spares = list(pool._spares[str(home)])
    pool.stop()
    for spare in spares:
        assert spare.process.terminations == 0, 'retire must wait the grace before close() signals'
        assert spare.process.returncode == 0, 'a slow-exiting spare still drains clean, never -15'


def test_retire_falls_back_to_the_signal_once_the_grace_expires(tmp_path, monkeypatch):
    """The grace is bounded, not a leash: a spare that IGNORES warm-quit must still die at
    the stop seam. Shorten RETIRE_WAIT_SECONDS, retire a child that never exits on its own,
    and pin the old fallback fires — exactly one signal, the child ends dead."""
    import gateway.session_worker_pool as pool_module
    monkeypatch.setattr(pool_module, 'RETIRE_WAIT_SECONDS', 0.3)
    pool, home = _pool(tmp_path, spawn=lambda argv, **kw: FakeWarmChild(argv, quit_latency=999.0, **kw))
    _warm(pool, home)
    spare = pool._spares[str(home)][0]
    t0 = time.monotonic()
    pool._retire(spare, 'grace-expiry drill')
    elapsed = time.monotonic() - t0
    assert spare.process.returncode == -15, 'the bounded signal fallback must still kill a deaf spare'
    assert spare.process.terminations == 1
    assert 0.3 <= elapsed < 5.0, f'grace waited {elapsed:.1f}s; must cost ~0.3s, never hang'


def test_real_subprocess_gets_its_grace_and_exits_zero(tmp_path):
    """The same contract over a REAL process (review round 1): the fake can only be as
    faithful as its author; this leg needs no faith. A child that reads the repo's frame
    codec and sleeps 0.25 s after warm-quit (interpreter shutdown is not instantaneous)
    must exit 0 through _retire_process. A retire that signals without waiting reads as
    exit -15 — measured 6/6 at the review head on the shipped pool."""
    repo_root = Path(__file__).resolve().parents[2]
    child = (
        'import sys, time\n'
        f'sys.path.insert(0, {str(repo_root)!r})\n'
        'from agent.managed_worker import read_frame\n'
        'while True:\n'
        '    frame = read_frame(sys.stdin.buffer)\n'
        "    if frame.get('type') == 'warm-quit':\n"
        '        time.sleep(0.25)  # die the way a real interpreter dies: not instantly\n'
        '        raise SystemExit(0)\n'
    )
    pool, _home = _pool(tmp_path)
    process = subprocess.Popen([sys.executable, '-c', child], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        pool._retire_process(process, drain=True)  # the real gateway-stop leg, real child
        assert process.returncode == 0, f'spare signal-died at retire: exit {process.returncode}'
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_unconfigured_and_malformed_knobs_never_arm_a_pool(tmp_path):
    home = tmp_path / 'launch'
    home.mkdir()
    assert pool_settings(home) is None  # no config file at all
    (home / 'config.yaml').write_text(json.dumps(
        {'gateway': {'warm_workers': {'enabled': True, 'profiles': ['alpha'], 'spares_per_profile': 9}}}),
        encoding='utf-8')
    assert pool_settings(home) is None  # over-cap spares count: loudly disabled, never half-armed
    (home / 'config.yaml').write_text(json.dumps(
        {'gateway': {'warm_workers': {'enabled': True, 'profiles': ['alpha'], 'spares_per_profile': 2}}}),
        encoding='utf-8')
    settings = pool_settings(home)
    assert settings is not None and settings['enabled'] is True


def test_note_demand_warms_after_a_cold_spawn(tmp_path):
    pool, home = _pool(tmp_path)
    pool.note_demand(str(home))
    assert wait_until(lambda: len([s for s in pool._spares.get(str(home), []) if s.alive()]) >= 1,
                      timeout=5.0)


def test_profile_created_after_boot_gets_spares_on_the_next_sweep(tmp_path):
    # 'alpha' has no home yet at start: the configured name is skipped, not fatal.
    pool = WarmWorkerPool(_settings(), tmp_path, spawn=lambda argv, **kw: FakeWarmChild(argv, **kw))
    pool.start()
    assert pool._homes == {}
    home = tmp_path / 'alpha'
    home.mkdir(parents=True)
    (home / 'config.yaml').write_text(json.dumps({'model': {'default': 'm'}}), encoding='utf-8')
    pool.sweep()  # the create lands; the next sweep resolves it and warms on sight
    assert wait_until(lambda: len([s for s in pool._spares.get(str(home), []) if s.alive()]) >= 1,
                      timeout=5.0)
    pool.stop()


def test_name_dropped_from_the_config_list_drains_its_spares(tmp_path):
    pool, home = _pool(tmp_path)
    _warm(pool, home)
    spare = pool._spares[str(home)][0]
    pool._settings['profiles'] = []  # operator edited warm_workers.profiles; the next sweep obeys
    pool.sweep()
    assert pool._spares.get(str(home), []) == [] or [s for s in pool._spares[str(home)] if s.alive()] == []
    assert spare.process.returncode == 0
