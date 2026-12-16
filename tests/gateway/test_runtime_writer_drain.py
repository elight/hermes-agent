"""Real startup threads retain runtime exclusion after a drain deadline."""
import asyncio
import os
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest


def _threading_shim(**swaps):
    """The ``threading`` namespace with only the named attributes swapped; every
    other attribute stays the real thing.

    Install this on the consumer modules that spawn during the startup window
    (t_b38f0229 recipe, class-method leg by t_98b913c8) — never write ``start``
    on the SHARED ``threading.Thread`` class: the old hijack held for the whole
    window (two subprocess lock probes plus waits included), so every unrelated
    spawn process-wide was recorded into ``threads`` and joined-alive asserted
    in the finally — a telemetry QueueListener surviving that loop was a flake
    waiting for an emit inside the window.
    """
    return SimpleNamespace(**{**vars(threading), **swaps})


@pytest.fixture(autouse=True)
def _telemetry_off(monkeypatch):
    """Hermetic telemetry knob: the deployed gateway env exports
    HERMES_PERF_TELEMETRY=1 and every kanban worker shell inherits it, so
    "offline" must be a fixture guarantee, not runner luck (t_b38f0229 pin).
    """
    import perf_telemetry

    monkeypatch.setattr(perf_telemetry, "ENABLED", False)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize('partial_start', [False, True])
def test_live_runtime_writers_prevent_final_lock_release(tmp_path, monkeypatch, partial_start):
    from gateway import run
    from gateway.run_bootstrap import _start_gateway_start_cron_and_housekeeping
    from gateway.status import acquire_gateway_runtime_lock, release_gateway_runtime_lock
    from cron import scheduler_provider, scheduler_thread

    home = tmp_path / 'runtime'
    home.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(home))
    gate = threading.Event()
    started = threading.Event()
    threads = []

    class Provider:
        name = 'fixture'
        def start(self, stop, **kwargs):
            started.set()
            gate.wait(20)

    provider = Provider()
    monkeypatch.setattr(scheduler_provider, 'resolve_cron_scheduler', lambda: provider)
    monkeypatch.setattr(scheduler_provider, 'scheduler_for_profile_mode', lambda p, **kw: p)
    monkeypatch.setattr(run, '_start_gateway_housekeeping', lambda *a, **kw: gate.wait(20))

    class _RecordingStart(threading.Thread):
        """Records every startup spawn the two consumers below make; the partial-start
        arm fails the housekeeping spawn exactly as a thread-limit refusal would."""

        def start(self):
            if self.name == 'gateway-housekeeping' and partial_start:
                raise RuntimeError('owned thread-start failure')
            threads.append(self)
            return super().start()

    # The startup window spawns through exactly two namespace owners (verified by traceback
    # probe): gateway-housekeeping is built by _start_gateway_start_cron_and_housekeeping,
    # whose body pulls threading AT CALL TIME from gateway.run's globals
    # (run_bootstrap.py:456 `from gateway.run import (..., threading)`) — so run is that
    # construction's consumer module, NOT run_bootstrap; cron.scheduler_thread builds the
    # SupervisedTickerThread through its own globals. Shimming both covers every thread the
    # old process-wide Thread.start hijack recorded — and nothing else.
    for consumer in (run, scheduler_thread):
        monkeypatch.setattr(consumer, 'threading', _threading_shim(Thread=_RecordingStart))
    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=False), adapters={})

    async def start():
        return _start_gateway_start_cron_and_housekeeping(runner)

    probe = '''
from gateway.status import acquire_gateway_runtime_lock, release_gateway_runtime_lock
claimed = acquire_gateway_runtime_lock()
print('CLAIMED', claimed)
if claimed:
    release_gateway_runtime_lock()
'''

    def contender():
        result = subprocess.run([sys.executable, '-c', probe], env=os.environ.copy(),
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15, check=False)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    assert acquire_gateway_runtime_lock()
    try:
        if partial_start:
            with pytest.raises(RuntimeError, match='owned thread-start failure'):
                asyncio.run(start())
        else:
            asyncio.run(start())
        assert started.wait(5)
        assert contender() == 'CLAIMED False'
        release_gateway_runtime_lock()
        assert contender() == 'CLAIMED False', 'final cleanup unlocked while a runtime writer survived'
    finally:
        gate.set()
        for thread in threads:
            thread.join(5)
            assert not thread.is_alive()
        release_gateway_runtime_lock()
    assert contender() == 'CLAIMED True'
