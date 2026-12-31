"""GatewayOwner teardown reclaims the loop even on the unhappy paths (t_b990c583).

Pins two reclaim guarantees of ``close()``:

- A dead loop thread must not stall teardown. Scheduling the drain coroutine
  onto a stopped loop queues work nothing will ever run, so the pre-guard code
  burned the full 30 s ``_run`` timeout before closing; ``_quiesce`` now skips
  the drain when the thread is already gone and closes promptly.
- ``close()`` is idempotent (the ``_closed`` latch): a test body calling
  ``close()`` plus the fixture's ``finally`` close must not double-teardown.
"""
import time

from tests.fixtures.gateway_owner import GatewayOwner


def test_close_after_loop_thread_death_is_prompt_and_closes(tmp_path, monkeypatch):
    owner = GatewayOwner(tmp_path, monkeypatch)
    owner.loop.call_soon_threadsafe(owner.loop.stop)
    owner.thread.join(5)
    assert not owner.thread.is_alive()  # premise: the loop thread is already gone
    started = time.monotonic()
    owner.close()
    elapsed = time.monotonic() - started
    # Pre-guard bytes waited out the 30 s _run timeout on the dead loop first.
    assert elapsed < 10.0, f"close() burned {elapsed:.1f}s on a dead loop thread"
    assert owner.loop.is_closed()


def test_close_is_idempotent(tmp_path, monkeypatch):
    owner = GatewayOwner(tmp_path, monkeypatch)
    owner.close()
    owner.close()  # second call must be a latch no-op, not a second teardown
    assert owner.loop.is_closed()
