"""The stale-call breaker tells the model picker which models are benched (t_48cfee67).

When a session's consecutive-stale streak crosses the give-up threshold the breaker has
"opened" for that (provider, model): Hermes stops trying. Until now only that one session
knew. ``agent.model_breaker`` keeps a small disk shadow the ``model.options`` picker can
read without any network probe, so the row can say "rate limited" instead of pretending
the model is fine. Recovery is the classic half-open step: the entry simply expires at
``backoff_until`` unless new stale kills re-anchor it.
"""

import json
import time

import pytest

from agent import model_breaker


class _Agent:
    def __init__(self, provider="custom:gpud", model="claude-sub/sonnet-5.5"):
        self.provider = provider
        self.model = model
        self._consecutive_stale_streams = 0


def _stale(agent, times):
    for _ in range(times):
        model_breaker.note_stale(agent)


@pytest.fixture
def bench_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_STREAM_STALE_GIVEUP", "3")
    monkeypatch.delenv("HERMES_MODEL_BENCH_BACKOFF_SECONDS", raising=False)
    return home


def _benches(home):
    path = home / "model_breaker.json"
    if not path.exists():
        return []
    return json.loads(path.read_text())["benches"]


def test_below_threshold_bumps_only_the_streak(bench_home):
    agent = _Agent()
    _stale(agent, 2)
    assert agent._consecutive_stale_streams == 2
    assert _benches(bench_home) == []


def test_crossing_the_threshold_opens_the_bench(bench_home):
    agent = _Agent()
    _stale(agent, 3)
    rows = _benches(bench_home)
    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "custom:gpud" and row["model"] == "claude-sub/sonnet-5.5"
    assert row["streak"] == 3
    assert pytest.approx(row["backoff_until"] - row["opened_at"], abs=5) == 300
    assert agent._consecutive_stale_streams == 3


def test_backoff_window_is_configurable(bench_home, monkeypatch):
    monkeypatch.setenv("HERMES_MODEL_BENCH_BACKOFF_SECONDS", "45")
    _stale(_Agent(), 3)
    row = _benches(bench_home)[0]
    assert pytest.approx(row["backoff_until"] - row["opened_at"], abs=5) == 45


def test_giveup_zero_never_records(bench_home, monkeypatch):
    monkeypatch.setenv("HERMES_STREAM_STALE_GIVEUP", "0")
    _stale(_Agent(), 10)
    assert _benches(bench_home) == []


def test_repeated_opens_extend_the_bench_and_keep_the_first_trip(bench_home, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(model_breaker, "_now", lambda: now[0])
    agent = _Agent()
    _stale(agent, 3)
    first = _benches(bench_home)[0]

    now[0] += 60.0
    model_breaker.note_stale(agent)
    second = _benches(bench_home)[0]
    assert second["opened_at"] == pytest.approx(first["opened_at"], abs=1)
    assert second["backoff_until"] > first["backoff_until"]
    assert second["streak"] == 4

    # After the extended window fully passes, a new trip starts a fresh episode.
    now[0] = second["backoff_until"] + 1
    fresh_agent = _Agent()
    _stale(fresh_agent, 3)
    fresh = _benches(bench_home)[0]
    assert fresh["opened_at"] == pytest.approx(now[0], abs=1)


def test_expired_benches_stop_being_live(bench_home, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(model_breaker, "_now", lambda: now[0])
    _stale(_Agent(), 3)
    assert [b["model"] for b in model_breaker.read_live()] == ["claude-sub/sonnet-5.5"]
    now[0] += 301
    assert model_breaker.read_live() == []


def test_benches_are_per_model_and_per_provider(bench_home):
    _stale(_Agent(), 3)
    _stale(_Agent(model="claude-sub/opus-5.5"), 3)
    _stale(_Agent(provider="anthropic"), 3)
    keyed = {(b["provider"], b["model"]) for b in _benches(bench_home)}
    assert keyed == {("custom:gpud", "claude-sub/sonnet-5.5"),
                     ("custom:gpud", "claude-sub/opus-5.5"),
                     ("anthropic", "claude-sub/sonnet-5.5")}


def test_identity_is_keyed_case_insensitively(bench_home):
    _stale(_Agent(provider="Custom:GPUD"), 3)
    _stale(_Agent(provider="custom:gpud"), 4)
    rows = _benches(bench_home)
    assert len(rows) == 1 and rows[0]["provider"] == "custom:gpud"


def test_corrupt_state_reads_empty_and_recovers(bench_home):
    (bench_home / "model_breaker.json").write_text("}{ not json")
    assert model_breaker.read_live() == []
    _stale(_Agent(), 3)
    assert len(_benches(bench_home)) == 1


def test_concurrent_opens_merge_instead_of_clobbering(bench_home):
    # Two session processes each open a bench on a different model. Every write is a
    # read-merge-write, so neither may lose the other's entry.
    _stale(_Agent(), 3)
    _stale(_Agent(model="claude-sub/opus-5.5"), 3)
    assert len(_benches(bench_home)) == 2


def test_unnamed_route_records_nothing(bench_home):
    unnamed_provider = _Agent(provider="")
    _stale(unnamed_provider, 5)
    unnamed_model = _Agent(model="")
    _stale(unnamed_model, 5)
    assert _benches(bench_home) == []
    assert unnamed_provider._consecutive_stale_streams == 5, "the streak itself still moves"


def test_backoff_clamped_to_sane_bounds(bench_home, monkeypatch):
    monkeypatch.setenv("HERMES_MODEL_BENCH_BACKOFF_SECONDS", "999999")
    _stale(_Agent(), 3)
    row = _benches(bench_home)[0]
    assert row["backoff_until"] - row["opened_at"] <= model_breaker.MAX_BACKOFF_SECONDS


def test_garbage_timestamps_are_dropped_not_read(bench_home):
    _stale(_Agent(model="claude-sub/opus-5.5"), 3)
    path = bench_home / "model_breaker.json"
    state = json.loads(path.read_text())
    state["benches"].append({"provider": "custom:gpud", "model": "ghost-model",
                             "opened_at": "soon", "backoff_until": "whenever"})
    path.write_text(json.dumps(state))
    assert [b["model"] for b in model_breaker.read_live()] == ["claude-sub/opus-5.5"]


def test_stale_kill_path_delegates_to_the_breaker(bench_home):
    # The response path's bump IS the seam: _bump_stale_streak must route through
    # note_stale (that is what gets the bench on disk for the picker), and a breaker
    # that explodes must never reach the caller -- the response outranks the label.
    from agent import chat_completion_helpers as helpers

    seen = []

    def record(agent):
        seen.append(agent)
        agent._consecutive_stale_streams = 7  # what note_stale would have bumped

    def explode(agent):
        raise RuntimeError("breaker on fire")

    original = model_breaker.note_stale
    agent = _Agent()
    try:
        model_breaker.note_stale = record
        helpers._bump_stale_streak(agent)
        assert seen == [agent], "the bump must delegate to the breaker, not bump privately"
        assert agent._consecutive_stale_streams == 7

        model_breaker.note_stale = explode
        helpers._bump_stale_streak(_Agent())  # must not raise: response path outranks
    finally:
        model_breaker.note_stale = original
