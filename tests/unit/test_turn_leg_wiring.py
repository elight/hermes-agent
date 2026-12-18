"""The leg instrumentation is actually attached to the steps it names (t_e4c49984).

``test_turn_legs.py`` pins the metric contract. These pin the two things that contract is
worthless without: the histogram moves when a REAL step runs, and the worker->owner frame
grammar still refuses anything it does not recognise (t_e4c49984 widened ``ready`` by one
key, which is exactly the kind of change that quietly turns a strict validator into a loose
one — so the refusals are pinned beside the acceptance).
"""

import time
from types import SimpleNamespace

import pytest

import perf_metrics
import turn_legs


@pytest.fixture(autouse=True)
def _clean_registry():
    perf_metrics.reset()
    turn_legs.reset()
    yield
    perf_metrics.reset()
    turn_legs.reset()


def _count(leg):
    return sum(int(line.rsplit(" ", 1)[1])
               for line in perf_metrics.render().splitlines()
               if line.startswith("hermes_perf_turn_leg_seconds_count")
               and f'leg="{leg}"' in line)


def test_the_tool_registry_step_reports_itself_when_it_actually_runs():
    """A cold process's real registry pass, not a stand-in: this is the ~1 s boot leg."""
    from tools.registry import discover_builtin_tools

    turn_legs.bind_turn(profile="evan", model="claude-opus-4-1", surface="tui_gateway")
    assert _count("tool_registry") == 0
    modules = discover_builtin_tools()
    assert modules, "discovery imported nothing — the leg would be measuring an empty step"
    assert _count("tool_registry") == 1


class _ProviderMemory:
    """The MemoryProvider surface ``_memory_turn_start_and_prefetch`` drives."""

    def __init__(self):
        self.asks = []

    def on_turn_start(self, *args, **kwargs):
        pass

    def prefetch_all(self, query, *, session_id=""):
        deadline = time.monotonic() + 0.01
        while time.monotonic() < deadline:  # bounded poll loop: a leg too fast to measure would
            pass  # read as ~0 and the >=0.01 s assert below could not catch a dead timer
        self.asks.append(query)
        return "recalled context"

    def describe_recall(self):
        return ""


def _agent_with(memory):
    return SimpleNamespace(_memory_manager=memory, session_id="s1", _user_turn_count=1,
                           _emit_status=lambda *a, **k: None)


def test_the_memory_prefetch_reports_itself_and_still_returns_what_the_provider_gave():
    from agent.turn_context import _memory_turn_start_and_prefetch

    memory = _ProviderMemory()
    turn_legs.bind_turn(profile="evan", model="m", surface="matrix")
    out = _memory_turn_start_and_prefetch(_agent_with(memory), "why is the gateway restarting",
                                          None, "")

    assert out == "recalled context"          # timing changed nothing about the step
    assert memory.asks == ["why is the gateway restarting"]
    assert _count("memory_recall") == 1
    seconds = [float(line.rsplit(" ", 1)[1]) for line in perf_metrics.render().splitlines()
               if line.startswith("hermes_perf_turn_leg_seconds_sum")
               and 'leg="memory_recall"' in line]
    assert seconds and seconds[0] >= 0.01


# ── the worker->owner frame grammar (t_e4c49984 widened it by exactly one key) ──────


def test_ready_accepts_the_legs_key_and_reports_the_boot_bag():
    from gateway.session_managed_worker import ready_frame_legs

    assert ready_frame_legs({"type": "ready", "pid": 7, "legs": {"imports": 3.1}}, 7) == {"imports": 3.1}


def test_ready_from_an_older_worker_without_the_legs_key_is_still_ready():
    from gateway.session_managed_worker import ready_frame_legs

    assert ready_frame_legs({"type": "ready", "pid": 7}, 7) == {}


@pytest.mark.parametrize("frame", [
    {"type": "ready", "pid": 7, "legs": {"imports": 3.1}, "extra": 1},  # unknown key: refused
    {"type": "ready", "pid": 8, "legs": {}},                            # not our child
    {"type": "ready", "legs": {}},                                      # no pid to verify
    {"type": "ready", "pid": 7, "legs": "imports=3.1"},                 # wrong shape -> no legs
    {"type": "result", "pid": 7, "legs": {}},                           # not ready
])
def test_ready_still_refuses_everything_the_grammar_does_not_allow(frame):
    """A permissive validator would let a stranger child claim a session's turn."""
    from gateway.session_managed_worker import ready_frame_legs

    accepted = ready_frame_legs(frame, 7)
    if frame["type"] == "ready" and "legs" in frame and not isinstance(frame["legs"], dict):
        assert accepted == {}, "a malformed bag is dropped; the frame is still a valid ready"
    else:
        assert accepted is None


def test_ingesting_a_ready_bag_lands_on_the_owners_series_under_the_owners_labels():
    from gateway.session_managed_worker import ready_frame_legs

    legs = ready_frame_legs({"type": "ready", "pid": 7, "legs": {"imports": 30.5, "mcp_discovery": 0.2}}, 7)
    turn_legs.ingest(legs, profile="principal-engineer", model="claude-opus-4-1", surface="tui_gateway")

    lines = [line for line in perf_metrics.render().splitlines()
             if line.startswith("hermes_perf_turn_leg_seconds_count")]
    assert len(lines) == 2
    assert all('profile="principal-engineer"' in line and 'surface="tui_gateway"' in line
               for line in lines), lines
