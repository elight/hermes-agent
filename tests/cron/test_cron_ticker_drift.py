"""Ticker loop period contract: sleep to a deadline — a grid, not a duration.

Both ticker loops (single-profile and multiplex) schedule tick k on the deadline grid
``anchor + k * interval``: a healthy tick sleeps to the next grid point, and a tick that
overruns the interval drops the slots it overran (skip-ahead) and resumes on the grid.
The #114467 burst-firing guarantee is structural: no zero-length sleep, and two ticks
never start less than one interval apart. Behaviour contract per ``cron/AGENTS.md``:
loose bounds on a virtual clock, no sleeping.
"""
from itertools import pairwise
from unittest.mock import patch

import pytest

import cron.scheduler_provider as sp

INTERVAL = 60.0
ANCHOR = 100.0  # _FakeTime.now when the loop starts = the grid anchor


class _FakeTime:
    now = ANCHOR

    @classmethod
    def monotonic(cls):
        return cls.now


class _RecordingStop:
    def __init__(self, cycles):
        self.waits = []
        self._cycles = cycles

    def is_set(self):
        return len(self.waits) >= self._cycles

    def wait(self, timeout=None):
        self.waits.append(timeout)
        _FakeTime.now += timeout
        return self.is_set()


def _grid_off(instant):
    """Distance from ``instant`` to the nearest grid point (0 when on-grid)."""
    rem = (instant - ANCHOR) % INTERVAL
    return min(rem, INTERVAL - rem)


def _drive(loop, tmp_path, monkeypatch, *, tick_cost, cycles, starts=None):
    """Run the real ticker loop on a virtual clock; return (waits, elapsed virtual seconds).

    ``tick_cost`` is a float (seconds per tick) or a list consumed one tick at a time.
    ``starts``, when given, collects the virtual instant each tick begins (before its cost).
    """
    _FakeTime.now = ANCHOR
    monkeypatch.setattr(sp, "time", _FakeTime)
    stop = _RecordingStop(cycles)
    provider = sp.InProcessCronScheduler()
    costs = list(tick_cost) if isinstance(tick_cost, list) else [tick_cost] * cycles

    def fake_tick(*args, **kwargs):
        if starts is not None:
            starts.append(_FakeTime.now)
        _FakeTime.now += costs.pop(0)
        return 0

    (tmp_path / "cron").mkdir(exist_ok=True)
    profile_homes = None if loop == "single" else [("p1", tmp_path)]
    with patch.object(provider, "recover_interrupted", return_value=0), \
         patch("cron.scheduler.tick", side_effect=fake_tick), \
         patch("cron.jobs.record_ticker_heartbeat"), \
         patch("cron.jobs.clear_ticker_error"):
        provider.start(stop, interval=INTERVAL, profile_homes=profile_homes)
    return stop.waits, _FakeTime.now - ANCHOR


@pytest.mark.parametrize("loop", ["single", "multiplex"])
def test_ticker_period_does_not_accumulate_tick_cost(loop, tmp_path, monkeypatch):
    """Scheduled instants stay at k * interval: error must not grow with k."""
    cycles = 20
    waits, elapsed = _drive(loop, tmp_path, monkeypatch, tick_cost=0.25, cycles=cycles)
    assert len(waits) == cycles
    assert all(0 < w < INTERVAL for w in waits), waits
    # Sleep-after-work would put this at cycles * (interval + 0.25) = +5s of drift.
    assert abs(elapsed - cycles * INTERVAL) < 0.1


@pytest.mark.parametrize("loop", ["single", "multiplex"])
def test_ticker_overrun_rebaselines_instead_of_bursting(loop, tmp_path, monkeypatch):
    """A tick longer than the interval drops its overrun slots and resumes on the grid.

    Deliberate contract update (card t_fded46dd, ticker grid): the old pin
    ``all(w == INTERVAL)`` froze the re-anchor implementation detail (sleep a full extra
    interval after an overrun) instead of the #114467 guarantee. Under the grid the waits
    after a 1.7-interval tick are 0.3 * INTERVAL — short but never zero — and tick starts
    stay exactly two intervals apart, which is what burst-firing prevention means.
    """
    starts = []
    waits, _ = _drive(
        loop, tmp_path, monkeypatch, tick_cost=1.7 * INTERVAL, cycles=3, starts=starts
    )
    assert all(0 < w < INTERVAL for w in waits), waits
    assert all(_grid_off(s) == pytest.approx(0.0, abs=1e-6) for s in starts), starts
    steps = [b - a for a, b in pairwise(starts)]
    assert all(s == pytest.approx(2 * INTERVAL) for s in steps), starts


@pytest.mark.parametrize("loop", ["single", "multiplex"])
def test_ticker_host_suspend_resumes_on_the_grid(loop, tmp_path, monkeypatch):
    """One hour-long tick (host suspend) resumes without a burst of back-to-back ticks.

    The first wait after an exact-multiple overrun is exactly INTERVAL: grid points are
    INTERVAL apart and the next one must land STRICTLY after completion, which was exactly
    on a grid point. That is the opposite of a burst — every later wait is short.
    """
    starts = []
    waits, _ = _drive(
        loop, tmp_path, monkeypatch,
        tick_cost=[3600.0, 0.25, 0.25, 0.25], cycles=4, starts=starts,
    )
    assert all(0 < w <= INTERVAL for w in waits), waits
    assert all(w < INTERVAL for w in waits[1:]), waits
    assert all(_grid_off(s) == pytest.approx(0.0, abs=1e-6) for s in starts), starts
    steps = [b - a for a, b in pairwise(starts)]
    assert all(s >= INTERVAL - 1e-6 for s in steps), starts
