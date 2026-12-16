"""Cron external-worker launches are paced: cap + deterministic jitter (t_3adfb2f2).

Grid-aligned schedules (*/5, every 5m) dispatch 3-6 workers inside one 60 s tick, and every
one of them pays a ~1-core boot at the same instant. The launch lane must therefore
(a) never let more than ``cron.external_worker_boot_concurrency`` (default 2) boots run
concurrently, and (b) spread the waiters by a deterministic per-job-id offset so the same
wave order replays identically in every process instead of turning into a thundering herd.
A launch that finds the gate free starts immediately: a lone fire never waits for the
spread. A waiter that cannot get a slot within ``acquire_timeout`` launches anyway: the
cap must never silently stop a watchdog from firing.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import subprocess
import sys
import threading
import time

import pytest


@pytest.fixture(autouse=True)
def _fresh_gate():
    from cron import scheduler_launch_pace as pace

    pace._reset_gate_for_tests()
    yield
    pace._reset_gate_for_tests()


# --- deterministic offset -----------------------------------------------------


def test_boot_offset_is_deterministic_per_job_id():
    from cron.scheduler_launch_pace import boot_offset_seconds

    assert boot_offset_seconds("06aa118c62ba") == boot_offset_seconds("06aa118c62ba")


def test_boot_offset_matches_sha256_formula_across_process_boundary():
    """The offset must be reproducible in ANY process (no per-boot RNG): a child
    interpreter must compute the identical value for the same job id and spread."""
    from cron.scheduler_launch_pace import boot_offset_seconds

    job_id, spread = "bb2cf36efb3b", 8.0
    child = subprocess.run(
        [sys.executable, "-c",
         "import json,sys;from cron.scheduler_launch_pace import boot_offset_seconds;"
         "print(json.dumps(boot_offset_seconds(sys.argv[1], spread_seconds=float(sys.argv[2]))))",
         job_id, str(spread)],
        capture_output=True, text=True, timeout=60, check=True,
    )
    assert float(child.stdout.strip()) == boot_offset_seconds(job_id, spread_seconds=spread)


def test_boot_offset_is_bounded_and_spreads_multi_job_waves():
    """A multi-part wave must produce distinct offsets: a fixture where only the first
    token matters would confirm a constant-zero implementation."""
    from cron.scheduler_launch_pace import boot_offset_seconds

    offsets = [boot_offset_seconds(f"job-{i}", spread_seconds=8.0) for i in range(6)]
    assert all(0.0 <= o < 8.0 for o in offsets)
    assert len(set(offsets)) >= 2, f"wave offsets collapsed to one value: {offsets}"


def test_boot_offset_zero_spread_is_zero():
    from cron.scheduler_launch_pace import boot_offset_seconds

    assert boot_offset_seconds("job-1", spread_seconds=0.0) == 0.0


# --- gate semantics -----------------------------------------------------------


def test_free_gate_launches_immediately_without_offset_sleep():
    from cron.scheduler_launch_pace import launch_boot_slot

    slept: list[float] = []
    with launch_boot_slot("job-1", capacity=2, sleep=slept.append):
        assert slept == []


def test_contended_launch_sleeps_the_deterministic_offset_before_queueing():
    from cron.scheduler_launch_pace import boot_offset_seconds, launch_boot_slot

    slept: list[float] = []
    with launch_boot_slot("job-1", capacity=1, sleep=slept.append):
        slept.clear()
        with launch_boot_slot("job-2", capacity=1, sleep=slept.append):
            pass
    assert slept and slept[0] == boot_offset_seconds("job-2", spread_seconds=8.0)


def test_equal_edge_capacity_one_serializes_two_launches():
    """The cap bites at exactly ``capacity`` concurrent holders: with capacity 1 the
    second launch must observe zero free slots. Flipping the acquire comparison must
    redden this test."""
    from cron.scheduler_launch_pace import launch_boot_slot

    inflight = []
    peak = []

    def hold(release: threading.Event, tag: str):
        with launch_boot_slot(tag, capacity=1, sleep=lambda s: None):
            inflight.append(tag)
            peak.append(len(inflight))
            release.wait(5)
            inflight.remove(tag)

    ev_a, ev_b = threading.Event(), threading.Event()
    a = threading.Thread(target=hold, args=(ev_a, "job-a"))
    a.start()
    time.sleep(0.2)  # let the first holder settle inside the gate
    b = threading.Thread(target=hold, args=(ev_b, "job-b"))
    b.start()
    time.sleep(0.3)
    assert len(inflight) == 1, f"cap=1 allowed {len(inflight)} simultaneous boots"
    assert inflight == ["job-a"]
    ev_a.set()
    a.join(10)
    b.join(10)
    assert peak == [1, 1]


def test_gate_never_exceeds_capacity_under_wave_pressure():
    """Six simultaneous grid-aligned fires, capacity 2: at most two boot sections may
    be live at any sampled instant."""
    from cron.scheduler_launch_pace import launch_boot_slot

    inflight = 0
    peak = 0
    lock = threading.Lock()

    def fire(i: int):
        nonlocal inflight, peak
        with launch_boot_slot(f"job-{i}", capacity=2, sleep=lambda s: None):
            with lock:
                inflight += 1
                peak = max(peak, inflight)
            time.sleep(0.05)
            with lock:
                inflight -= 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fire, range(6)))
    assert peak <= 2


def test_slot_released_on_exception_exit():
    from cron.scheduler_launch_pace import launch_boot_slot

    with pytest.raises(RuntimeError):
        with launch_boot_slot("job-1", capacity=1, sleep=lambda s: None):
            raise RuntimeError("launch blew up")
    # The slot came back: a second holder enters without queueing/sleeping.
    slept: list[float] = []
    with launch_boot_slot("job-2", capacity=1, sleep=slept.append):
        assert slept == []


def test_acquire_timeout_launches_anyway_without_a_slot():
    """The cap must never stop a fire: a stuck holder may delay, never forbid."""
    from cron.scheduler_launch_pace import launch_boot_slot

    with launch_boot_slot("job-hog", capacity=1, sleep=lambda s: None):
        entered = False
        with launch_boot_slot("job-starved", capacity=1, sleep=lambda s: None,
                              acquire_timeout=0.1):
            entered = True
        assert entered


def test_capacity_and_spread_come_from_config(monkeypatch):
    import hermes_cli.config as cfgmod

    monkeypatch.setattr(
        cfgmod, "load_config_readonly",
        lambda: {"cron": {"external_worker_boot_concurrency": 1,
                          "external_worker_boot_spread_seconds": 3.0}},
    )
    from cron import scheduler_launch_pace as pace

    assert pace.boot_concurrency() == 1
    assert pace.boot_spread_seconds() == 3.0
    # The config value must be OBSERVED by the gate, not just readable: with a hog
    # holding the only configured slot, a second launch queues (and only escapes via
    # its timeout). An ignored capacity=1 would let it in instantly.
    with pace.launch_boot_slot("job-a", sleep=lambda s: None):
        started = time.monotonic()
        with pace.launch_boot_slot("job-b", sleep=lambda s: None, acquire_timeout=0.05):
            waited = time.monotonic() - started
        assert waited >= 0.04, f"capacity=1 from config was ignored (entered in {waited:.3f}s)"


def test_invalid_or_missing_config_falls_back_to_default_two():
    import hermes_cli.config as cfgmod

    for raw in ({}, {"cron": {}}, {"cron": {"external_worker_boot_concurrency": 0}},
                {"cron": {"external_worker_boot_concurrency": -3}},
                {"cron": {"external_worker_boot_concurrency": "banana"}},
                {"cron": None}):
        cfgmod.load_config_readonly = lambda raw=raw: raw  # type: ignore[assignment]
        try:
            from cron import scheduler_launch_pace as pace
            assert pace.boot_concurrency() == 2, raw
        finally:
            del cfgmod.load_config_readonly  # type: ignore[attr-defined]
