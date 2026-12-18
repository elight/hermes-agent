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
        # Outer slot stays held, so the inner launch queues: cap its queue wait (the
        # point under test is the OFFSET sleep before queueing, not the fail-open leg,
        # which test_acquire_timeout_launches_anyway_without_a_slot pins separately).
        with launch_boot_slot("job-2", capacity=1, sleep=slept.append,
                              acquire_timeout=0.2):
            pass
    assert slept and slept[0] == boot_offset_seconds("job-2", spread_seconds=8.0)


def test_equal_edge_capacity_one_serializes_two_launches():
    """The cap bites at exactly ``capacity`` concurrent holders: with capacity 1 the
    second launch must observe zero free slots, and must still get through once the
    holder leaves. Flipping the acquire comparison must redden this test."""
    from cron.scheduler_launch_pace import launch_boot_slot
    from tests.waiting import wait_until

    inflight: list[str] = []
    peak: list[int] = []

    def hold(release: threading.Event, tag: str, at_gate: threading.Event):
        at_gate.set()  # body begun; the slot acquire is the very next statement
        with launch_boot_slot(tag, capacity=1, sleep=lambda s: None):
            inflight.append(tag)
            peak.append(len(inflight))
            release.wait(5)
            inflight.remove(tag)

    ev_a, ev_b = threading.Event(), threading.Event()
    gate_a, gate_b = threading.Event(), threading.Event()
    a = threading.Thread(target=hold, args=(ev_a, "job-a", gate_a))
    a.start()
    gate_a.wait(5)
    assert wait_until(lambda: inflight == ["job-a"], timeout=5,
                      what="first holder to enter the cap=1 gate")

    b = threading.Thread(target=hold, args=(ev_b, "job-b", gate_b))
    b.start()
    gate_b.wait(5)
    # A broken cap would append job-b within microseconds of it reaching the gate:
    # give over-admission a grace window to manifest, then pin serialisation.
    try:
        wait_until(lambda: len(inflight) >= 2, timeout=0.5,
                   what="over-admission by a broken cap=1 gate (must NOT happen)")
        violated = True
    except AssertionError:
        violated = False
    assert not violated, f"cap=1 allowed {len(inflight)} simultaneous launches"
    assert inflight == ["job-a"]

    ev_a.set()
    a.join(10)
    # The waiter still gets through once the holder leaves (paced, never starved):
    assert wait_until(lambda: inflight == ["job-b"], timeout=5,
                      what="job-b to take the freed slot")
    ev_b.set()
    b.join(10)
    assert peak == [1, 1]


def test_gate_never_exceeds_capacity_under_wave_pressure():
    """Six simultaneous grid-aligned fires, capacity 2: at most two boot sections may
    be live at any sampled instant. Holders park inside the section on an Event (not a
    sleep) so the sample window is whatever the test makes of it."""
    from cron.scheduler_launch_pace import launch_boot_slot
    from tests.waiting import wait_until

    inflight = 0
    peak = 0
    lock = threading.Lock()
    release = threading.Event()

    def fire(i: int):
        nonlocal inflight, peak
        with launch_boot_slot(f"job-{i}", capacity=2, sleep=lambda s: None):
            with lock:
                inflight += 1
                peak = max(peak, inflight)
            release.wait(10)  # hold the boot window until the test releases it
            with lock:
                inflight -= 1

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(fire, i) for i in range(6)]
        assert wait_until(lambda: inflight == 2, timeout=5,
                          what="two holders inside the cap=2 gate")
        # Third+ fires queue behind the cap while the first two park inside their
        # sections; a broken cap lets one in — give it a grace window to show.
        try:
            wait_until(lambda: inflight > 2, timeout=0.5,
                       what="over-admission past cap=2 (must NOT happen)")
            violated = True
        except AssertionError:
            violated = False
        release.set()
        for f in futures:
            f.result(timeout=15)
    assert not violated, "gate admitted a third concurrent boot"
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
