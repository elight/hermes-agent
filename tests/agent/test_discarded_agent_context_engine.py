"""A discarded agent shuts down the context engine cloned for it, and nobody else's.

Regression source: an engine with a queued maintenance job stayed reachable after its agent was
evicted, so every evicted agent left its database handles open until the gateway restarted.
"""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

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

    def shutdown(self):
        self.shutdowns += 1
        self.threads.append(threading.current_thread())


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
