"""A discarded agent shuts down the context engine cloned for it, and nobody else's.

Regression source: an engine with a queued maintenance job stayed reachable after its agent was
evicted, so every evicted agent left its database handles open until the gateway restarted.
"""

import os
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.conversation_compression import session_engine
from agent.agent_init import _select_context_engine
from agent.conversation_compression.session_engine import shut_down_owned_context_engine
from run_agent import AIAgent

CONFIG = {"context": {"engine": "stub"}}


class _Engine:
    name = "stub"

    def __init__(self):
        self.shutdowns, self.threads = 0, []

    def clone_for_agent(self):
        return _Engine()

    def shutdown(self) -> bool:
        self.shutdowns += 1
        self.threads.append(threading.current_thread())
        return True


def _agent(shared):
    with patch("hermes_cli.plugins.get_plugin_context_engine", return_value=shared), \
            patch("plugins.context_engine.load_context_engine", return_value=None):
        return SimpleNamespace(context_compressor=_select_context_engine(CONFIG), _context_engine_session_db=None)


def test_only_the_discarded_agents_engine_is_shut_down():
    shared = _Engine()
    gone, alive = _agent(shared), _agent(shared)
    db = gone._context_engine_session_db = MagicMock()
    shut_down_owned_context_engine(gone).join(5)
    assert gone.context_compressor.shutdowns == 1
    assert (alive.context_compressor.shutdowns, shared.shutdowns) == (0, 0)
    assert gone.context_compressor.threads != [threading.current_thread()]  # may wait on a compaction
    db.close.assert_called_once_with()


def test_second_release_does_nothing():
    agent = _agent(_Engine())
    shut_down_owned_context_engine(agent).join(5)
    assert shut_down_owned_context_engine(agent) is None
    assert agent.context_compressor.shutdowns == 1


def test_an_engine_that_clones_to_itself_is_never_shut_down():
    shared = _Engine()
    shared.clone_for_agent = lambda: shared
    assert shut_down_owned_context_engine(_agent(shared)) is None
    assert shared.shutdowns == 0


@pytest.mark.parametrize("engine", [None, SimpleNamespace(name="compressor"), MagicMock()])
def test_other_engines_are_left_alone(engine):
    assert shut_down_owned_context_engine(SimpleNamespace(context_compressor=engine)) is None


@pytest.mark.parametrize("release", ["release_clients", "close"])
def test_both_ways_of_discarding_an_agent_release_the_engine(release):
    agent = object.__new__(AIAgent)
    agent.context_compressor = _agent(_Engine()).context_compressor
    getattr(AIAgent, release)(agent)
    for thread in threading.enumerate():
        if thread.name == "context-engine-shutdown":
            thread.join(5)
    assert agent.context_compressor.shutdowns == 1


class _DeferredEngine(_Engine):
    def __init__(self, results, events=None):
        super().__init__()
        self._results = iter(results)
        self.events = events if events is not None else []
        self.calls = 0

    def shutdown(self):
        self.calls += 1
        self.events.append("shutdown")
        result = next(self._results, True)
        if result is not False:
            self.shutdowns += 1
        return result


class _PersistentDeferredEngine(_Engine):
    def __init__(self):
        super().__init__()
        self.release = threading.Event()
        self.calls = 0

    def shutdown(self):
        self.calls += 1
        return self.release.is_set()


class _SQLiteEngine(_Engine):
    def __init__(self, db_path, results):
        super().__init__()
        self._results = iter(results)
        self.connections = [sqlite3.connect(db_path, check_same_thread=False) for _ in range(3)]
        self.calls = 0

    def shutdown(self):
        self.calls += 1
        result = next(self._results, True)
        if result is True:
            for connection in self.connections:
                connection.close()
            self.connections.clear()
        return result


class _SQLiteSessionDB:
    def __init__(self, db_path):
        self.connection = sqlite3.connect(db_path, check_same_thread=False)

    def close(self):
        self.connection.close()


def _sqlite_fd_count(db_path):
    prefix = os.path.realpath(os.fspath(db_path))
    count = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            target = os.path.realpath(f"/proc/self/fd/{fd}")
        except OSError:
            continue
        if target == prefix or target.startswith(prefix + "-"):
            count += 1
    return count


def test_deferred_shutdown_is_retried_before_the_session_db_closes():
    shared = _Engine()
    events = []
    engine = _DeferredEngine([False, False, True], events)
    shared.clone_for_agent = lambda: engine
    agent = _agent(shared)
    db = agent._context_engine_session_db = MagicMock()
    db.close.side_effect = lambda: events.append("db_close")

    thread = shut_down_owned_context_engine(agent)
    assert thread is not None
    thread.join(5)

    assert not thread.is_alive()
    assert engine.calls == 3
    assert engine.shutdowns == 1
    assert engine.__dict__["_hermes_agent_clone"] is False
    db.close.assert_called_once_with()
    assert events == ["shutdown", "shutdown", "shutdown", "db_close"]


def test_legacy_none_shutdown_is_retried_before_the_session_db_closes():
    """None is ambiguous, not proof that an engine closed its connections."""
    shared = _Engine()
    events = []
    engine = _DeferredEngine([None, True], events)
    shared.clone_for_agent = lambda: engine
    agent = _agent(shared)
    db = agent._context_engine_session_db = MagicMock()
    db.close.side_effect = lambda: events.append("db_close")

    thread = shut_down_owned_context_engine(agent)
    assert thread is not None
    thread.join(5)

    assert not thread.is_alive()
    assert engine.calls == 2
    db.close.assert_called_once_with()
    assert events == ["shutdown", "shutdown", "db_close"]


def test_persistent_deferral_is_bounded_and_preserves_ownership(monkeypatch):
    monkeypatch.setattr(session_engine, "_SHUTDOWN_RETRY_INTERVAL_SECONDS", 0.001, raising=False)
    monkeypatch.setattr(session_engine, "_SHUTDOWN_RETRY_DEADLINE_SECONDS", 0.05, raising=False)
    shared = _Engine()
    engine = _PersistentDeferredEngine()
    shared.clone_for_agent = lambda: engine
    agent = _agent(shared)
    db = agent._context_engine_session_db = MagicMock()

    thread = shut_down_owned_context_engine(agent)
    assert thread is not None
    try:
        thread.join(2)
        assert not thread.is_alive()
        assert engine.calls >= 1
        assert engine.__dict__["_hermes_agent_clone"] is True
        assert engine.__dict__["_hermes_agent_shutdown_started"] is False
        assert agent._context_engine_session_db is db
        db.close.assert_not_called()
    finally:
        # Let the pre-deadline implementation finish instead of leaving its daemon spinning.
        engine.release.set()
        thread.join(2)


def test_session_db_close_failure_keeps_ownership_for_retry():
    agent = _agent(_Engine())
    db = agent._context_engine_session_db = MagicMock()
    db.close.side_effect = [RuntimeError("close failed"), None]

    first = shut_down_owned_context_engine(agent)
    assert first is not None
    first.join(5)

    assert not first.is_alive()
    assert agent.context_compressor.__dict__["_hermes_agent_clone"] is True
    assert agent._context_engine_session_db is db
    assert db.close.call_count == 1

    second = shut_down_owned_context_engine(agent)
    assert second is not None
    second.join(5)

    assert not second.is_alive()
    assert agent.context_compressor.__dict__["_hermes_agent_clone"] is False
    assert agent._context_engine_session_db is None
    assert db.close.call_count == 2


def test_thread_start_failure_keeps_the_agent_ownership_for_retry(monkeypatch):
    agent = _agent(_Engine())
    db = agent._context_engine_session_db = MagicMock()

    def fail_start(_thread):
        raise RuntimeError("thread start failed")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="thread start failed"):
        shut_down_owned_context_engine(agent)

    assert agent.context_compressor._hermes_agent_clone is True
    assert agent._context_engine_session_db is db
    db.close.assert_not_called()


def test_agent_close_retries_legacy_none_before_closing_session_db():
    shared = _Engine()
    events = []
    engine = _DeferredEngine([None, True], events)
    shared.clone_for_agent = lambda: engine
    agent = object.__new__(AIAgent)
    agent.__dict__["context_compressor"] = _agent(shared).context_compressor
    db = MagicMock()
    agent.__dict__["_context_engine_session_db"] = db
    db.close.side_effect = lambda: events.append("db_close")

    agent.close()
    for thread in list(threading.enumerate()):
        if thread.name == "context-engine-shutdown":
            thread.join(5)

    assert engine.calls == 2
    assert engine.__dict__["_hermes_agent_clone"] is False
    db.close.assert_called_once_with()
    assert events == ["shutdown", "shutdown", "db_close"]


@pytest.mark.platforms("linux")
def test_repeated_clones_release_sqlite_descriptors_after_deferred_shutdown(tmp_path):
    db_path = tmp_path / "lcm.db"
    connection = sqlite3.connect(db_path)
    connection.execute("create table lcm_rows (id integer primary key, payload text)")
    connection.execute("insert into lcm_rows(payload) values (?)", ("keep",))
    connection.commit()
    connection.close()
    baseline = _sqlite_fd_count(db_path)

    for _ in range(3):
        shared = _Engine()
        engine = _SQLiteEngine(db_path, [False, None, True])
        shared.clone_for_agent = lambda engine=engine: engine
        agent = _agent(shared)
        agent._context_engine_session_db = _SQLiteSessionDB(db_path)

        thread = shut_down_owned_context_engine(agent)
        assert thread is not None
        thread.join(5)

        assert not thread.is_alive()
        assert _sqlite_fd_count(db_path) == baseline
        assert engine.calls == 3

    connection = sqlite3.connect(db_path)
    try:
        assert connection.execute("select payload from lcm_rows").fetchall() == [("keep",)]
    finally:
        connection.close()
