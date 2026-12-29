"""write_json frame serialization, the usage ticker lifecycle, tui-verbose tool events."""
import json
import sys
import threading
import time
import types
import pytest
from tui_gateway import server

from ._helpers import (
    _BrokenStdout,
    _ChunkyStdout,
    _ImmediateThread,
    _inline_spawn_context_thread,
    _session,
    _threading_shim,
)


def test_write_json_serializes_concurrent_writes(monkeypatch):
    """Assert StdioTransport holds _stdout_lock across the full stream.write.

    The old char-by-char sleep mock made this test take long enough that
    leftover background write_json calls from earlier cases in this file
    could append an extra line (intermittent ``assert 9 == 8`` on CI/main).
    Match the WS concurrent-send check: count in-flight writes, and only
    assert on frames that carry this test's marker payload.
    """
    marker = "x" * 24
    active = 0
    max_active = 0
    gate = threading.Lock()
    frames: list[str] = []

    class RecordingStdout:
        def write(self, text: str) -> int:
            nonlocal active, max_active
            with gate:
                active += 1
                max_active = max(max_active, active)
            try:
                # Release the GIL while "in write" so a missing outer lock
                # would let another thread bump max_active above 1.
                time.sleep(0.01)
                frames.append(text)
            finally:
                with gate:
                    active -= 1
            return len(text)

        def flush(self) -> None:
            return None

    monkeypatch.setattr(server, "_real_stdout", RecordingStdout())

    barrier = threading.Barrier(8)

    def _worker(seq: int) -> None:
        barrier.wait(timeout=5)
        server.write_json({"seq": seq, "text": marker})

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()

    assert max_active == 1

    ours = []
    for frame in frames:
        assert frame.endswith("\n"), frame
        obj = json.loads(frame)
        if obj.get("text") == marker and "seq" in obj:
            ours.append(obj)

    assert {obj["seq"] for obj in ours} == set(range(8))
    assert len(ours) == 8


def test_write_json_returns_false_on_broken_pipe(monkeypatch):
    monkeypatch.setattr(server, "_real_stdout", _BrokenStdout())

    assert server.write_json({"ok": True}) is False


def test_write_json_unserializable_payload_becomes_error_frame(monkeypatch, caplog):
    """The stdio twin of the WS guard (#92506): an unserializable result must reach the Ink TUI /
    stdio bridge as a JSON-RPC error frame with the original id plus a log line, not kill the pool
    worker silently while the client waits forever."""
    import datetime
    import logging

    out = _ChunkyStdout()
    monkeypatch.setattr(server, "_real_stdout", out)
    with caplog.at_level(logging.ERROR, logger="tui_gateway.transport"):
        assert server.write_json({"jsonrpc": "2.0", "id": "profiles",
                                  "result": {"created": datetime.datetime(2026, 8, 22)}}) is True
    frame = json.loads("".join(out.parts))
    assert frame["id"] == "profiles" and frame["error"]["code"] == -32603
    assert "datetime" in frame["error"]["message"]
    assert any(rec.levelno >= logging.ERROR for rec in caplog.records)


def test_write_json_drops_detached_ws_frames(monkeypatch):
    out = _ChunkyStdout()
    monkeypatch.setattr(server, "_real_stdout", out)
    server._sessions["detached-sid"] = {"transport": server._detached_ws_transport}
    try:
        assert server.write_json({
            "jsonrpc": "2.0",
            "method": "event",
            "params": {"session_id": "detached-sid", "type": "message.delta"},
        }) is False
        assert out.parts == []
    finally:
        server._sessions.pop("detached-sid", None)


@pytest.mark.parametrize("count", [0, 3])
def test_get_usage_projects_live_compression_count(count):
    agent = types.SimpleNamespace(
        context_compressor=types.SimpleNamespace(compression_count=count),
        model="test-model",
    )

    assert server._get_usage(agent)["compressions"] == count


def test_usage_ticker_emits_wrapped_usage_payload(monkeypatch):
    # The live ticker must nest the snapshot under a "usage" key, matching the
    # message.complete / session.info payloads the desktop & TUI handlers read
    # as payload.usage. Emitting the bare _get_usage() dict (payload.input/total
    # …) silently drops every live tick on the client side.
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append((event_type, sid, payload))
    )
    snapshot = {"input": 1200, "total": 1280}
    monkeypatch.setattr(server, "_get_usage", lambda agent: dict(snapshot))

    stop, thread = server._start_usage_ticker("sess-1", object(), interval=0.01)
    # The dedup baseline is sampled synchronously inside _start_usage_ticker,
    # so this mutation is guaranteed to read as the first counter movement.
    snapshot["total"] = 2400
    try:
        deadline = time.time() + 1.0
        while not events and time.time() < deadline:
            time.sleep(0.01)
    finally:
        stop.set()
        thread.join(timeout=2.0)

    assert events, "ticker never emitted"
    event_type, sid, payload = events[0]
    assert event_type == "session.usage"
    assert sid == "sess-1"
    assert payload == {"usage": {"input": 1200, "total": 2400}}


def test_usage_ticker_skips_unchanged_snapshots(monkeypatch):
    # A single long API call leaves the token counters frozen for many
    # intervals; the ticker must emit nothing at all (the client already has
    # the turn-start values from the previous message.complete / session.info).
    # Only a changed snapshot emits.
    events: list[dict] = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append(payload)
    )
    snapshot = {"input": 1200, "total": 1280}
    monkeypatch.setattr(server, "_get_usage", lambda agent: dict(snapshot))

    stop, thread = server._start_usage_ticker("sess-1", object(), interval=0.01)
    try:
        # ~15 ticks with counters frozen at the turn-start baseline: zero frames.
        time.sleep(0.15)
        assert events == []

        # Counters move → the next tick emits the new snapshot.
        snapshot["total"] = 2400
        deadline = time.time() + 1.0
        while not events and time.time() < deadline:
            time.sleep(0.01)
    finally:
        stop.set()
        thread.join(timeout=2.0)

    assert events == [{"usage": {"input": 1200, "total": 2400}}]


def test_usage_ticker_baseline_sampled_before_thread_start(monkeypatch):
    """The dedup baseline must be sampled synchronously in _start_usage_ticker,
    not inside the ticker thread: a late-scheduled thread would otherwise seed
    itself with counters the turn's first API call already bumped, absorbing
    that first growth so it never emits."""
    events: list[dict] = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append(payload)
    )
    snapshot = {"input": 1200, "total": 1280}
    monkeypatch.setattr(server, "_get_usage", lambda agent: dict(snapshot))

    class _SlowStartThread(threading.Thread):
        def start(self):
            # Deterministic stand-in for a scheduler delay: the turn's first
            # API call bumps the counters before the ticker thread ever runs.
            snapshot["total"] = 2400
            super().start()

    monkeypatch.setattr(server, "_RealThread", _SlowStartThread)

    stop, thread = server._start_usage_ticker("sess-1", object(), interval=0.01)
    try:
        deadline = time.time() + 1.0
        while not events and time.time() < deadline:
            time.sleep(0.01)
    finally:
        stop.set()
        thread.join(timeout=2.0)

    # An in-thread seed would have read 2400 as the baseline and stayed
    # silent; the synchronous seed (1280) sees it as the first growth.
    assert events == [{"usage": {"input": 1200, "total": 2400}}]


def test_usage_ticker_stop_join_prevents_late_ticks(monkeypatch):
    """The stop sequence (set + join) must guarantee no session.usage after it
    returns: a tick captured mid-turn but emitted after message.complete would
    roll the client's final usage back to a stale snapshot (clients merge
    payload.usage unconditionally)."""
    events: list[str] = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append(event_type)
    )

    in_snapshot = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def _blocking_get_usage(agent):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"total": 0}  # dedup seed
        # First real tick: hold it mid-snapshot so the stop lands while the
        # iteration is already past the stop.wait() gate.
        in_snapshot.set()
        release.wait(2.0)
        return {"total": 999}

    monkeypatch.setattr(server, "_get_usage", _blocking_get_usage)

    stop, thread = server._start_usage_ticker("sess-1", object(), interval=0.01)
    assert in_snapshot.wait(2.0), "ticker never reached a snapshot"

    # Turn ends while the tick is mid-snapshot: run the exact stop sequence
    # _run_prompt_submit uses, then emit message.complete.
    stop.set()
    release.set()
    thread.join(timeout=2.0)
    assert not thread.is_alive(), "ticker thread survived the stop sequence"
    server._emit("message.complete", "sess-1", {})

    # The in-flight tick was dropped (stop re-checked before emit), so nothing
    # can land after — let alone overwrite — the final usage.
    assert "session.usage" not in events
    assert events[-1] == "message.complete"


def test_run_prompt_submit_never_ticks_after_message_complete(monkeypatch):
    """End-to-end ordering through _run_prompt_submit: live session.usage ticks
    happen strictly before message.complete, never after it."""
    events: list[str] = []
    tick_seen = threading.Event()

    def _record_emit(event_type, sid, payload=None):
        events.append(event_type)
        if event_type == "session.usage":
            tick_seen.set()

    monkeypatch.setattr(server, "_emit", _record_emit)

    counter = {"n": 0}

    def _moving_usage(agent):
        counter["n"] += 1
        return {"total": counter["n"]}  # moves every sample → every tick emits

    monkeypatch.setattr(server, "_get_usage", _moving_usage)
    real_ticker = server._start_usage_ticker
    monkeypatch.setattr(
        server,
        "_start_usage_ticker",
        lambda sid, agent, interval=1.0: real_ticker(sid, agent, interval=0.01),
    )
    monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
    import agent.memory_provider as _memory_provider  # t_b38f0229 seam
    monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
    monkeypatch.setattr(server, "make_stream_renderer", lambda cols: None)
    monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
    monkeypatch.setattr(server, "_get_db", lambda: None)

    class _Agent:
        def run_conversation(
            self,
            prompt,
            conversation_history=None,
            stream_callback=None,
            persist_user_message=None,
        ):
            # Hold the turn open until at least one live tick has fired.
            assert tick_seen.wait(5.0), "no live tick during the turn"
            return {"final_response": "done", "messages": [], "completed": True}

    server._sessions["sid"] = _session(agent=_Agent())
    try:
        server.handle_request(
            {
                "id": "1",
                "method": "prompt.submit",
                "params": {"session_id": "sid", "text": "hello"},
            }
        )
    finally:
        server._sessions.pop("sid", None)

    assert "session.usage" in events
    assert "message.complete" in events
    last_tick = max(i for i, e in enumerate(events) if e == "session.usage")
    assert last_tick < events.index("message.complete")


def test_usage_ticker_unbounded_join_waits_out_blocked_emit(monkeypatch):
    """A tick stalled inside _emit (a transport write can block up to
    _WS_WRITE_TIMEOUT_S = 10s on a stalled event loop) must be waited out by
    the stop sequence, not abandoned: stop.set() + an unbounded join may only
    return after the in-flight emit has fully flushed, so nothing can land
    after message.complete."""
    order: list[str] = []
    in_emit = threading.Event()
    release = threading.Event()

    def _stalled_emit(event_type, sid, payload):
        in_emit.set()
        release.wait(10.0)  # the stalled transport write
        order.append(event_type)

    monkeypatch.setattr(server, "_emit", _stalled_emit)

    counter = {"n": 0}

    def _moving_usage(agent):
        counter["n"] += 1
        return {"total": counter["n"]}  # moves every sample → a tick emits

    monkeypatch.setattr(server, "_get_usage", _moving_usage)

    stop, thread = server._start_usage_ticker("sess-1", object(), interval=0.01)
    assert in_emit.wait(2.0), "no tick got in flight"

    # Run the exact stop sequence _run_prompt_submit uses, on a side thread so
    # the test can observe whether it returns while the emit is still stuck.
    stopped = threading.Event()

    def _stop_sequence():
        stop.set()
        thread.join()
        stopped.set()

    stopper = threading.Thread(target=_stop_sequence, daemon=True)
    stopper.start()

    # While the tick is stalled in the transport write, the stop sequence must
    # NOT complete — a timed join returning here is exactly the bug: the
    # caller would proceed to message.complete with the tick still pending.
    assert not stopped.wait(0.2), "stop sequence returned with the tick still in flight"

    release.set()
    assert stopped.wait(2.0), "stop sequence never completed after the emit flushed"
    stopper.join(timeout=2.0)

    # The flushed tick strictly precedes anything the caller emits afterwards.
    order.append("message.complete")
    assert order == ["session.usage", "message.complete"]


def test_tui_verbose_tool_details_fail_closed_when_redaction_fails(monkeypatch):
    redact_module = types.ModuleType("agent.redact")

    def fail_redaction(*_args, **_kwargs):
        raise RuntimeError("redaction unavailable")

    redact_module.redact_sensitive_text = fail_redaction
    monkeypatch.setitem(sys.modules, "agent.redact", redact_module)

    assert server._redact_tui_verbose_text("api_key=secret") == ""
    assert server._tool_args_text({"api_key": "secret"}) == ""
    assert server._tool_result_text("token=secret") == ""


def test_tui_verbose_tool_details_are_capped_before_emit(monkeypatch):
    monkeypatch.setattr(server, "_TUI_VERBOSE_TEXT_MAX_CHARS", 12)
    monkeypatch.setattr(server, "_TUI_VERBOSE_TEXT_MAX_LINES", 2)

    capped = server._cap_tui_verbose_text("one\ntwo\nthree\nfour")

    assert capped.endswith("three\nfour")
    assert "one" not in capped


def test_tui_verbose_default_cap_stays_small(monkeypatch):
    # Regression guard for #34095: the verbose tool text shipped to the TUI is
    # rendered into a persisted, expanded-by-default trail block for the whole
    # session. Raising this cap back toward the old 16KB re-introduces the Ink
    # render-tree blowup that silently OOM-killed the TUI. Keep it small.
    huge = "x" * 40_000
    capped = server._cap_tui_verbose_text(huge)

    assert len(capped) < 2_000


def test_tui_verbose_tool_events_omit_details_when_redaction_fails(monkeypatch):
    redact_module = types.ModuleType("agent.redact")

    def fail_redaction(*_args, **_kwargs):
        raise RuntimeError("redaction unavailable")

    redact_module.redact_sensitive_text = fail_redaction
    monkeypatch.setitem(sys.modules, "agent.redact", redact_module)

    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append((event_type, sid, payload))
    )
    monkeypatch.setitem(
        server._sessions,
        "redaction-test",
        {"tool_progress_mode": "verbose", "tool_started_at": {}},
    )

    server._on_tool_start("redaction-test", "tool-1", "terminal", {"command": "pwd"})
    server._on_tool_complete("redaction-test", "tool-1", "terminal", {"command": "pwd"}, "done")

    assert events[0][0] == "tool.start"
    assert events[1][0] == "tool.complete"
    assert "args_text" not in events[0][2]
    assert "result_text" not in events[1][2]


def test_tui_tool_output_risk_event_exposes_metadata_without_raw_output(monkeypatch):
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append((event_type, sid, payload))
    )
    monkeypatch.setitem(
        server._sessions,
        "risk-test",
        {"tool_progress_mode": "all"},
    )

    server._on_tool_progress(
        "risk-test",
        "tool.output_risk",
        "web_extract",
        tool_call_id="tool-1",
        risk_metadata={
            "risk": "high",
            "findings": ["prompt_injection"],
            "redacted": False,
        },
    )

    assert events == [(
        "tool.output_risk",
        "risk-test",
        {
            "tool_id": "tool-1",
            "name": "web_extract",
            "risk": "high",
            "findings": ["prompt_injection"],
            "redacted": False,
        },
    )]
    assert "result" not in events[0][2]


def test_tui_clarify_lifecycle_events_emit_when_tool_progress_off(monkeypatch):
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append((event_type, sid, payload))
    )
    monkeypatch.setitem(
        server._sessions,
        "clarify-off-test",
        {"tool_progress_mode": "off", "tool_started_at": {}},
    )

    args = {"questions": [{"question": "Pick one", "choices": ["A", "B"]}]}
    result = '{"responses":[{"question":"Pick one","choices_offered":["A","B"],"status":"answered","user_response":"A"}],"outcome":"submitted"}'

    server._on_tool_start("clarify-off-test", "tool-clarify", "clarify", args)
    server._on_tool_complete("clarify-off-test", "tool-clarify", "clarify", args, result)

    assert [event[0] for event in events] == ["tool.start", "tool.complete"]
    assert events[0][2]["name"] == "clarify"
    assert events[0][2]["tool_id"] == "tool-clarify"
    assert events[1][2]["result"]["responses"][0]["user_response"] == "A"


def test_tui_non_interactive_tool_lifecycle_stays_hidden_when_tool_progress_off(monkeypatch):
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append((event_type, sid, payload))
    )
    monkeypatch.setitem(
        server._sessions,
        "terminal-off-test",
        {"tool_progress_mode": "off", "tool_started_at": {}},
    )

    server._on_tool_start("terminal-off-test", "tool-1", "terminal", {"command": "pwd"})
    server._on_tool_complete("terminal-off-test", "tool-1", "terminal", {"command": "pwd"}, "done")

    assert events == []
