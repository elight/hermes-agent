"""Async auxiliary planning must not perform warm lookups on the event loop."""
import threading

import pytest

from agent import auxiliary_client as auxiliary


@pytest.mark.asyncio
async def test_async_aux_plan_runs_off_the_event_loop(monkeypatch):
    lookup_threads = []

    def plan(*_args, **_kwargs):
        lookup_threads.append(threading.current_thread())
        raise RuntimeError("stop after recording the planning thread")

    monkeypatch.setattr(auxiliary, "_plan_aux_call", plan)

    with pytest.raises(RuntimeError, match="stop after recording"):
        await auxiliary.async_call_llm(task="compression", messages=[])

    assert len(lookup_threads) == 1
    assert lookup_threads[0] is not threading.main_thread()
