"""Self-tests for the asyncio thread tripwire (t_b990c583).

Pins the counting/limit/disable logic; the module-boundary install in
``tests/conftest.py`` is exercised by the whole suite staying green.
"""
import threading

import pytest

from tests.asyncio_thread_guard import (
    ENV_DISABLE,
    ENV_LIMIT,
    check,
    live_asyncio_threads,
)


def _spawn_named(name, stop_event):
    thread = threading.Thread(target=stop_event.wait, name=name, daemon=True)
    thread.start()
    return thread


@pytest.fixture
def fake_workers():
    stop = threading.Event()
    workers = [_spawn_named(f"asyncio_{i}", stop) for i in range(3)]
    filler = _spawn_named("not-an-asyncio-thread", stop)
    yield workers
    stop.set()
    for thread in workers + [filler]:
        thread.join(5)


def test_counts_only_asyncio_named_threads(fake_workers):
    names = {thread.name for thread in live_asyncio_threads()}
    assert {"asyncio_0", "asyncio_1", "asyncio_2"} <= names
    assert "not-an-asyncio-thread" not in names


def test_check_passes_under_the_limit(fake_workers, monkeypatch):
    monkeypatch.delenv(ENV_LIMIT, raising=False)
    assert check("test_module") is None  # 3 < default limit


def test_check_fails_over_the_limit(fake_workers, monkeypatch):
    monkeypatch.setenv(ENV_LIMIT, "1")
    failure = check("test_module")
    assert failure is not None
    assert "asyncio_" in failure and "test_module" in failure


def test_check_disable_env_returns_none(fake_workers, monkeypatch):
    monkeypatch.setenv(ENV_LIMIT, "0")
    monkeypatch.setenv(ENV_DISABLE, "0")
    assert check("test_module") is None


def test_check_survives_a_garbage_limit_value(fake_workers, monkeypatch):
    monkeypatch.setenv(ENV_LIMIT, "plenty")
    assert check("test_module") is None
