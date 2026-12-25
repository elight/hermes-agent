"""Async auxiliary warm route resolution stays off the loop without moving client planning."""
import asyncio
import threading

import pytest

from agent import auxiliary_client as auxiliary


@pytest.mark.asyncio
async def test_async_aux_route_resolution_runs_off_the_event_loop(monkeypatch):
    loop_thread = threading.current_thread()
    route_threads = []

    def resolve_route(*_args, **_kwargs):
        route_threads.append(threading.current_thread())
        raise RuntimeError("stop after recording route resolution")

    monkeypatch.setattr(auxiliary, "_resolve_task_provider_model", resolve_route)

    with pytest.raises(RuntimeError, match="stop after recording route resolution"):
        await auxiliary.async_call_llm(task="compression", messages=[])

    assert len(route_threads) == 1
    assert route_threads[0] is not loop_thread


@pytest.mark.asyncio
async def test_async_aux_route_resolution_and_planning_run_offloop_with_owner_loop(monkeypatch):
    loop_thread = threading.current_thread()
    loop = asyncio.get_running_loop()
    route_threads = []
    plan_threads = []
    plan_loops = []

    def resolve_route(*_args, **_kwargs):
        route_threads.append(threading.current_thread())
        return ("custom", "model-A", "http://127.0.0.1:8080/v1", "key", "chat_completions")

    def plan(*_args, **_kwargs):
        plan_threads.append(threading.current_thread())
        plan_loops.append(auxiliary._current_event_loop())
        raise RuntimeError("stop after recording the planning thread")

    monkeypatch.setattr(auxiliary, "_resolve_task_provider_model", resolve_route)
    monkeypatch.setattr(auxiliary, "_plan_aux_call", plan)

    with pytest.raises(RuntimeError, match="stop after recording"):
        await auxiliary.async_call_llm(task="compression", messages=[])

    assert len(route_threads) == 1
    assert route_threads[0] is not loop_thread
    assert len(plan_threads) == 1
    assert plan_threads[0] is not loop_thread
    assert plan_loops[0] is loop


@pytest.mark.asyncio
async def test_async_vision_reuses_the_offloop_route(monkeypatch):
    loop_thread = threading.current_thread()
    loop = asyncio.get_running_loop()
    route_threads = []
    vision_calls = []
    vision_loops = []

    def resolve_route(*_args, **_kwargs):
        route_threads.append(threading.current_thread())
        return ("custom:gozer", "model-A", "http://127.0.0.1:8080/v1", "key", "chat_completions")

    def vision(*_args, **kwargs):
        vision_calls.append((threading.current_thread(), kwargs.get("resolved_route")))
        vision_loops.append(auxiliary._current_event_loop())
        raise RuntimeError("stop after vision route")

    monkeypatch.setattr(auxiliary, "_resolve_task_provider_model", resolve_route)
    monkeypatch.setattr(auxiliary, "resolve_vision_provider_client", vision)

    with pytest.raises(RuntimeError, match="stop after vision route"):
        await auxiliary.async_call_llm(task="vision", model="gozer:warm", messages=[])

    assert len(route_threads) == 1
    assert route_threads[0] is not loop_thread
    assert len(vision_calls) == 1
    assert vision_calls[0][0] is not loop_thread
    assert vision_loops[0] is loop
    assert vision_calls[0][1] is not None


@pytest.mark.asyncio
async def test_overlapping_async_calls_keep_the_loop_bound_client(monkeypatch):
    class FakeClient:
        def __init__(self):
            self.base_url = "http://127.0.0.1:8080/v1"
            self.closed = False

        def close(self):
            self.closed = True

    clients = []
    first_call_started = asyncio.Event()
    second_call_finished = asyncio.Event()
    call_count = 0

    def resolve_route(*_args, **_kwargs):
        return ("custom", "model-A", "http://127.0.0.1:8080/v1", "key", "chat_completions")

    def resolve_client(*_args, **_kwargs):
        client = FakeClient()
        clients.append(client)
        return client, "model-A"

    async def relay(client, _request_kwargs, **_kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_call_started.set()
            await asyncio.wait_for(second_call_finished.wait(), timeout=10)
        else:
            second_call_finished.set()
        if client.closed:
            raise RuntimeError("Cannot send a request, as the client has been closed")
        return {"ok": call_count}

    monkeypatch.setattr(auxiliary, "_resolve_task_provider_model", resolve_route)
    monkeypatch.setattr(auxiliary, "resolve_provider_client", resolve_client)
    monkeypatch.setattr(auxiliary, "_relay_async_completion", relay)
    monkeypatch.setattr(auxiliary, "_validate_llm_response", lambda response, *_args, **_kwargs: response)
    monkeypatch.setattr(auxiliary, "_acquire_async_aux_semaphore", lambda _task: None)
    auxiliary._client_cache.clear()

    async def run_pair():
        first = asyncio.create_task(
            auxiliary.async_call_llm(task="approval", messages=[{"role": "user", "content": "x"}])
        )
        await asyncio.wait_for(first_call_started.wait(), timeout=10)
        second = asyncio.create_task(
            auxiliary.async_call_llm(task="approval", messages=[{"role": "user", "content": "x"}])
        )
        return await asyncio.gather(first, second)

    try:
        results = await run_pair()
    finally:
        auxiliary._client_cache.clear()

    assert len(results) == 2
    assert all(result.get("ok") for result in results)
    assert len(clients) == 1
    assert not clients[0].closed


@pytest.mark.asyncio
async def test_ladder_generator_runs_offloop_with_owner_loop():
    loop_thread = threading.current_thread()
    loop = asyncio.get_running_loop()
    generator_threads = []
    generator_loops = []

    def ladder():
        generator_threads.append(threading.current_thread())
        generator_loops.append(auxiliary._current_event_loop())
        yield auxiliary._LadderStep("call", (None,))
        return "finished"

    async def perform(_step):
        return "response"

    result = await auxiliary._drive_ladder_async(ladder(), perform)

    assert result == "finished"
    assert len(generator_threads) == 1
    assert generator_threads[0] is not loop_thread
    assert generator_loops[0] is loop
