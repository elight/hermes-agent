"""Dead-summarizer budget deadlock (fleet incident 2026-11-29, ten killed kanban runs).

When the summary route is dead — lcm-x reports the no-op reasons ``summary route
unavailable`` or ``threshold sweep time budget spent before the first leaf`` — the
compression pass returns the transcript UNCHANGED for an infrastructure reason.
Hermes core must classify that as a temporary defer (transient-block, refund the
shared per-turn ``compression_attempts`` budget, ``failure_class``
``summary_tool_unavailable``), never as the ``no_progress`` compressibility verdict.
Burned attempts could only be rearmed by a COMPLETED compaction, which the burned
budget itself forbade: compaction died mid-turn, the transcript grew silently past
the window, and the provider's 400 killed the turn.

Pins four guarantees:

1. An infra no-op marks the transient-block signal and emits
   ``failure_class="summary_tool_unavailable"``; it must NOT arm structural backoff
   (an infra failure is not evidence about transcript shape).
2. A post-tool pass that no-ops under transient block refunds the attempt, mirroring
   the preflight gate's #97488 semantics (it already refunded; post-tool burned).
3. The anti-deadlock valve rearms a capped budget once per cooldown window while
   the provider keeps confirming over-threshold prompt counts — compaction may be
   throttled while context grows, never permanently banned.
4. A marathon turn whose summarizer dies and later recovers keeps attempting
   compaction past the old cap and commits as soon as the route recovers.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import agent.conversation_compression as cc
from agent.conversation_compression import (
    _engine_infra_noop_reason, compression_blocked_transiently, compress_context,
    compression_valve_rearm,
)
from agent.turn_overflow import _Recovery
from agent.turn_preflight import compress_after_tool_results
# Top-level (not lazy): importing run_agent executes hermes_bootstrap's interrupted-update
# settle, which stats the repo's .git dir — that must happen at collection time, OUTSIDE
# the home-IO guard's active window (a worktree's gitdir lives under the real hermes home).
from run_agent import AIAgent

THRESHOLD = 10_000


def _build_agent(tmp_path: Path, session_id: str):
    # Plain constructor like the sibling marathon suite: AIAgent wires the process-wide
    # persistence singletons, so it must NOT be handed a tmp storage handle / session id
    # here (that races global stores across tests). tmp_path stays as a cwd-free anchor.
    import os
    with patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}):
        agent = AIAgent(
            api_key="test-key",
            base_url="https://openrouter.ai/api/v1",
            model="test/model",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
    agent._compression_feasibility_checked = True
    return None, agent


def _messages(n: int = 12):
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i} " * 60}
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# 1. Classification of the engine's no-op reason
# ---------------------------------------------------------------------------


class TestInfraNoopClassification:
    @pytest.mark.parametrize("reason", [
        "summary route unavailable",
        "threshold sweep time budget spent before the first leaf",
        # Shared foreground-budget line, hard clock variant (lcm-x compaction.py:2964).
        "foreground budget stop before a leaf (time_budget_exhausted)",
    ])
    def test_infra_reasons_recognized(self, reason):
        assert _engine_infra_noop_reason(SimpleNamespace(_last_compression_noop_reason=reason)) == reason

    @pytest.mark.parametrize("reason", [
        "",
        "held",
        "empty message list",
        "engine shutting down",
        "compaction skipped: input not stored",
        "no eligible raw backlog outside fresh tail",
        # OPS ruling 2026-11-29: a soft-target stop is a HEALTHY engine pacing
        # itself — refunding it would hand out free attempts.
        "foreground budget stop before a leaf (soft_target_reached)",
        None,
    ])
    def test_structural_or_unrelated_reasons_not_infra(self, reason):
        assert _engine_infra_noop_reason(SimpleNamespace(_last_compression_noop_reason=reason)) == ""

    def test_engine_without_the_attribute_never_infra(self):
        # The built-in compressor has no noop-reason telemetry: unchanged behavior.
        assert _engine_infra_noop_reason(SimpleNamespace()) == ""

    def test_public_property_read_wins_over_private(self):
        # The lcm-x engine routes the PUBLIC property through _bypass_compress_state()
        # (bypass.py:52-60: self.__dict__ normally, the bypass state under a bypass
        # binding), so the private attribute can be stale there. Public reads first.
        obj = SimpleNamespace(
            last_compression_noop_reason="summary route unavailable",
            _last_compression_noop_reason="held",
        )
        assert _engine_infra_noop_reason(obj) == "summary route unavailable"

    def test_public_only_is_still_read(self):
        obj = SimpleNamespace(last_compression_noop_reason="summary route unavailable")
        assert _engine_infra_noop_reason(obj) == "summary route unavailable"

    def test_transient_predicate_accepts_the_new_prefix(self):
        agent = SimpleNamespace(_compression_blocked_transient=None, session_id="x")
        cc._mark_compression_blocked_transient(
            agent, SimpleNamespace(), "summary_tool_unavailable:summary route unavailable")
        assert compression_blocked_transiently(agent) is True
        agent2 = SimpleNamespace(_compression_blocked_transient=None, session_id="x")
        cc._mark_compression_blocked_transient(agent2, SimpleNamespace(), "ineffective")
        assert compression_blocked_transiently(agent2) is False  # permanent breaker stays unmarked


class TestInfraNoopIsNotNoProgress:
    """Driving the real ``compress_context``: an unchanged transcript whose engine
    reports an infra reason must set the transient signal, emit honest telemetry,
    and must not arm structural no-op backoff."""

    def _unchanged_agent(self, tmp_path, session_id, noop_reason):
        _db, agent = _build_agent(tmp_path, session_id)
        compressor = agent.context_compressor
        compressor.threshold_tokens = THRESHOLD
        compressor._last_compression_noop_reason = noop_reason
        compressor.compress = lambda messages, **_kw: list(messages)
        recorder = MagicMock()
        compressor._record_structural_no_op = recorder
        return agent, recorder

    def _run(self, agent, recorder_expected=None):
        live = _messages()
        with patch(
            "agent.conversation_compression_telemetry._log_attempt_record"
        ) as record:
            out, _ = compress_context(agent, live, "sys", approx_tokens=500_000)
        payload = record.call_args[0][0]
        return out, live, payload

    def test_infra_noop_marks_transient_and_reports_honest_class(self, tmp_path):
        agent, recorder = self._unchanged_agent(
            tmp_path, "INFRA_NOOP", "summary route unavailable")
        out, live, payload = self._run(agent, recorder)
        assert out == live  # transcript untouched
        assert compression_blocked_transiently(agent) is True, (
            "an infra no-op is a temporary defer; without the signal both "
            "automatic gates burn the shared budget toward compression_exhausted"
        )
        assert agent._compression_blocked_transient.startswith("summary_tool_unavailable:")
        assert payload["failure_class"] == "summary_tool_unavailable", (
            "telemetry must not claim no_progress (incompressible content) for a dead summarizer"
        )
        recorder.assert_not_called()

    def test_time_budget_noop_reason_also_infra(self, tmp_path):
        agent, recorder = self._unchanged_agent(
            tmp_path, "INFRA_NOOP_TB", "threshold sweep time budget spent before the first leaf")
        _out, _live, payload = self._run(agent)
        assert compression_blocked_transiently(agent) is True
        assert payload["failure_class"] == "summary_tool_unavailable"
        recorder.assert_not_called()

    def test_structural_noop_keeps_the_old_verdict(self, tmp_path):
        """No engine infra reason (built-in engine, or a genuinely unchanged
        transcript): backoff arms and no_progress remains — a truly incompressible
        session must still be able to exhaust the budget."""
        agent, recorder = self._unchanged_agent(tmp_path, "STRUCT_NOOP", "")
        _out, _live, payload = self._run(agent)
        assert compression_blocked_transiently(agent) is False
        assert payload["failure_class"] == "no_progress"
        recorder.assert_called_once()

    def test_soft_target_stop_is_not_refunded(self, tmp_path):
        """OPS ruling 2026-11-29: a healthy engine pacing at the soft foreground
        target keeps the compressibility verdict and burns its attempt — refunds are
        for dead routes and zero-leaf hard-budget burns, never for pacing stops."""
        agent, recorder = self._unchanged_agent(
            tmp_path, "SOFT_TARGET", "foreground budget stop before a leaf (soft_target_reached)")
        _out, _live, payload = self._run(agent)
        assert compression_blocked_transiently(agent) is False
        assert payload["failure_class"] == "no_progress"
        recorder.assert_called_once()


# ---------------------------------------------------------------------------
# 2. Post-tool refund under transient block (mirrors the preflight gate)
# ---------------------------------------------------------------------------


def _post_tool_compressor():
    compressor = MagicMock()
    compressor.threshold_tokens = THRESHOLD
    compressor.context_length = 200_000
    compressor.last_prompt_tokens = 12_000  # provider-reported, over threshold
    compressor.awaiting_real_usage_after_compression = False
    compressor.should_compress.side_effect = lambda t=None: (t or 0) >= THRESHOLD
    compressor.get_active_compression_failure_cooldown.return_value = None
    return compressor


class TestPostToolTransientRefund:
    def _run_gate(self, tmp_path, session_id, *, transient):
        _db, agent = _build_agent(tmp_path, session_id)
        agent.compression_enabled = True
        agent.context_compressor = _post_tool_compressor()
        live = _messages()

        def _noop_compress(messages, system_message, **_kw):
            # Engine returned the transcript unchanged (identity: the caller checks
            # `messages is input`) and published this pass's verdict.
            agent._compression_blocked_transient = (
                "summary_tool_unavailable:summary route unavailable" if transient else None)
            agent._compression_skipped_due_to_lock = None
            return messages, system_message

        with patch.object(agent, "_compress_context", side_effect=_noop_compress):
            verdict = compress_after_tool_results(
                agent, messages=live, system_message="sys", user_message="go",
                active_system_prompt="sys", conversation_history=None,
                compression_attempts=1, max_compression_attempts=3,
                effective_task_id=None, final_response=None, turn_exit_reason=None,
                current_turn_user_idx=0,
            )
        return verdict

    def test_transient_noop_refunds_the_attempt(self, tmp_path):
        """#97488's own docstring at the refund site already mandates this; the
        condition only checked lock-skip, so post-tool passes burned the budget."""
        verdict = self._run_gate(tmp_path, "PT_REFUND", transient=True)
        assert verdict.compression_attempts == 1, (
            "a transient-block no-op must not decrement the shared overflow-recovery budget"
        )

    def test_structural_noop_still_burns(self, tmp_path):
        verdict = self._run_gate(tmp_path, "PT_BURN", transient=False)
        assert verdict.compression_attempts == 2


# ---------------------------------------------------------------------------
# 3. Anti-deadlock valve
# ---------------------------------------------------------------------------


class TestAntiDeadlockValve:
    def test_requires_consecutive_over_threshold_calls_then_once_per_window(self):
        agent = SimpleNamespace()
        t0 = 1_000.0
        # Below the streak: no re-arm.
        assert compression_valve_rearm(agent, over_threshold=True, now=t0) is False
        assert compression_valve_rearm(agent, over_threshold=True, now=t0 + 1) is False
        # Streak reached, window fresh: one re-arm, and the streak resets.
        assert compression_valve_rearm(agent, over_threshold=True, now=t0 + 2) is True
        # Cooldown window: an immediate re-arm is refused even at a full streak.
        agent._compression_valve_streak = cc._VALVE_OVER_THRESHOLD_CALLS
        assert compression_valve_rearm(agent, over_threshold=True, now=t0 + 3) is False
        # After the window elapses, exactly one more re-arm is granted.
        later = t0 + 3 + cc._VALVE_REARM_COOLDOWN_SECONDS
        assert compression_valve_rearm(agent, over_threshold=True, now=later) is True

    def test_under_threshold_response_resets_the_streak(self):
        agent = SimpleNamespace()
        compression_valve_rearm(agent, over_threshold=True, now=10.0)
        compression_valve_rearm(agent, over_threshold=True, now=11.0)
        assert compression_valve_rearm(agent, over_threshold=False, now=12.0) is False
        assert agent._compression_valve_streak == 0
        # Provider says there is headroom again: no re-arm on the next two calls.
        assert compression_valve_rearm(agent, over_threshold=True, now=13.0) is False
        assert compression_valve_rearm(agent, over_threshold=True, now=14.0) is False
        assert compression_valve_rearm(agent, over_threshold=True, now=15.0) is True

    def test_overflow_count_attempt_valve_opens_one_extra_pass(self, tmp_path):
        _db, agent = _build_agent(tmp_path, "VALVE_OVERFLOW_OPEN")
        agent._compression_valve_streak = cc._VALVE_OVER_THRESHOLD_CALLS - 1
        st = _Recovery(
            agent=agent, api_messages=[], system_message="sys", effective_task_id=None,
            api_call_count=2, max_compression_attempts=3, messages=[],
            active_system_prompt=None, conversation_history=None, approx_tokens=0,
            compression_attempts=3,
        )
        assert st.count_attempt() is None
        assert st.compression_attempts == 1, (
            "the valve hands the budget back (plus this pass) instead of killing the turn"
        )

    def test_overflow_count_attempt_inside_cooldown_still_exhausts(self, tmp_path):
        """A genuinely capped session (fresh valve window) must retain the terminal
        verdict — the valve throttles, it does not disable the backstop."""
        _db, agent = _build_agent(tmp_path, "VALVE_OVERFLOW_COOL")
        agent._compression_valve_streak = cc._VALVE_OVER_THRESHOLD_CALLS - 1
        agent._compression_valve_rearm_at = time.monotonic()  # just re-armed
        st = _Recovery(
            agent=agent, api_messages=[], system_message="sys", effective_task_id=None,
            api_call_count=2, max_compression_attempts=3, messages=[],
            active_system_prompt=None, conversation_history=None, approx_tokens=0,
            compression_attempts=3,
        )
        verdict = st.count_attempt()
        assert verdict is not None and verdict.action == "return"
        assert verdict.result["compression_exhausted"] is True


# ---------------------------------------------------------------------------
# 4. Kill-chain regression: marathon with a dying then recovering summarizer
# ---------------------------------------------------------------------------


def _tool_call(i: int):
    return SimpleNamespace(
        id=f"call_{i}", type="function",
        function=SimpleNamespace(name="web_search", arguments=f'{{"query": "x{i}"}}'),
    )


def _tool_response(i: int, prompt_tokens: int):
    msg = SimpleNamespace(content=None, reasoning_content=None, reasoning=None,
                          tool_calls=[_tool_call(i)])
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")],
        model="test/model",
        usage=SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=1,
                              total_tokens=prompt_tokens + 1),
    )


def _stop_response(prompt_tokens: int):
    msg = SimpleNamespace(content="done", reasoning_content=None, reasoning=None, tool_calls=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason="stop")],
        model="test/model",
        usage=SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=1,
                              total_tokens=prompt_tokens + 1),
    )


TOOL_DEFS = [{
    "type": "function",
    "function": {"name": "web_search", "description": "web_search tool",
                 "parameters": {"type": "object", "properties": {}}},
}]

BIG_TOOL_RESULT = "x" * 60_000


@pytest.fixture()
def marathon_agent():
    with (
        patch("model_tools.get_tool_definitions", return_value=TOOL_DEFS),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        a = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True, skip_context_files=True, skip_memory=True,
            max_iterations=20,
        )
    a.client = MagicMock()
    a._cached_system_prompt = "You are helpful."
    a._use_prompt_caching = False
    a._disable_streaming = True
    a.tool_delay = 0
    a.save_trajectories = False
    a.compression_enabled = True

    compressor = MagicMock()
    compressor.protect_first_n = 3
    compressor.protect_last_n = 20
    compressor.threshold_tokens = THRESHOLD
    compressor.context_length = 200_000
    compressor.last_prompt_tokens = 0
    compressor._verify_compaction_cleared_threshold = False
    compressor.awaiting_real_usage_after_compression = False
    compressor.should_compress.side_effect = lambda t=None: (t or 0) >= THRESHOLD
    compressor.should_defer_preflight_to_real_usage.return_value = False
    compressor.get_active_compression_failure_cooldown.return_value = None

    def _update_from_response(usage):
        compressor.last_prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        compressor._verify_compaction_cleared_threshold = False
        compressor.awaiting_real_usage_after_compression = False

    compressor.update_from_response.side_effect = _update_from_response
    a.context_compressor = compressor
    return a


def _run_dead_summarizer_marathon(agent, n_tool_iterations: int, *, recover_after: int | None):
    """One turn of oversized tool results with a summarizer that no-ops for an
    infra reason until iteration ``recover_after`` (None: never recovers). Provider
    usage sits AT the threshold, so the completed-compaction re-arm can never fire:
    survival must come from refunds, not from re-arm."""
    responses = [_tool_response(i, THRESHOLD) for i in range(n_tool_iterations)]
    responses.append(_stop_response(THRESHOLD))
    agent.client.chat.completions.create.side_effect = responses

    calls = []
    shrunk = []

    def _fake_compress(messages, system_message, **_kw):
        calls.append(len(messages))
        agent._compression_skipped_due_to_lock = None
        if recover_after is not None and len(calls) > recover_after:
            # Route recovered: a real compaction lands (transcript shrinks). The
            # provider-verification latch that arms here is CLEARED by the next
            # update_from_response, so the durable evidence of the commit is that
            # a pass returned a smaller transcript.
            agent._compression_blocked_transient = None
            agent.context_compressor._verify_compaction_cleared_threshold = True
            agent.context_compressor.awaiting_real_usage_after_compression = True
            compacted = [
                dict(m, content="[summarized]")
                if isinstance(m, dict) and len(str(m.get("content") or "")) > 5_000
                else m
                for m in messages
            ]
            shrunk.append(len(compacted) < len(messages)
                          or any(isinstance(m, dict) and m.get("content") == "[summarized]"
                                 for m in compacted))
            return compacted, "compressed prompt"
        # Dead summarizer: unchanged transcript + the engine's infra verdict.
        shrunk.append(False)
        agent._compression_blocked_transient = (
            "summary_tool_unavailable:summary route unavailable")
        return messages, system_message

    with (
        patch.object(agent, "_compress_context", side_effect=_fake_compress),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("model_tools.handle_function_call",
              lambda name, args, task_id=None, **kwargs: json.dumps(
                  {"ok": True, "payload": BIG_TOOL_RESULT})),
    ):
        result = agent.run_conversation("do a lot of tool work")
    return result, calls, shrunk


class TestDeadSummarizerKillChain:
    def test_infra_noops_never_close_automatic_compaction(self, marathon_agent):
        """3 consecutive infra no-ops must NOT close automatic compaction (card
        acceptance). Pre-fix the post-tool gate burned one attempt per no-op: the
        4th spike found the gate dark and the turn overflowed in silence."""
        assert marathon_agent.max_compression_attempts == 3
        result, calls, _shrunk = _run_dead_summarizer_marathon(
            marathon_agent, n_tool_iterations=8, recover_after=None)
        assert result["completed"] is True
        assert not result.get("compression_exhausted"), (
            "an infra-dead summarizer must never be reported as compression_exhausted"
        )
        assert len(calls) > 3, (
            f"automatic compaction stayed shut after {len(calls)} passes — "
            "infra no-ops burned the shared budget"
        )

    def test_recovered_route_compacts_again_past_the_old_cap(self, marathon_agent):
        """Refund → hold → retry → succeed: once the route recovers (past the old
        cap) the turn must commit real compactions again."""
        result, calls, shrunk = _run_dead_summarizer_marathon(
            marathon_agent, n_tool_iterations=8, recover_after=4)
        assert result["completed"] is True
        assert not result.get("compression_exhausted")
        assert len(calls) > 3
        assert any(shrunk), (
            "the recovered route's compaction must have committed: a pass after "
            "recovery had to return a smaller transcript "
            f"(pass transcript sizes: {calls})"
        )
