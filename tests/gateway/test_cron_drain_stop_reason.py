"""A gateway stop names its cause on every cron cancellation it fires (t_3bfb7f6a).

``stop_authority_work`` bare-``set()``s every in-flight cron cancellation event, so a run
torn down by a graceful restart falls back to the misleading ``"cron fire ownership was
lost"`` — ownership was never lost, the gateway drained. The stop paths now carry the same
cause strings they already record on managed turns (``_INTERRUPT_REASON_GATEWAY_RESTART`` /
``_INTERRUPT_REASON_GATEWAY_SHUTDOWN``) and stamp them on the cancellation events, so the
run aborts with an honest, classifiable cause.
"""
import threading
from types import SimpleNamespace

import pytest

import gateway.session_runtime_workers as srw
from cron.cancellation import (
    CancelRequest,
    ReasonedEvent,
    _CombinedCancelEvent,
    cancel_reason,
    request_cancel,
)
from gateway.run import (
    _INTERRUPT_REASON_GATEWAY_RESTART,
    _INTERRUPT_REASON_GATEWAY_SHUTDOWN,
)


def _authority(**overrides):
    authority = SimpleNamespace(
        _cron_cancellations={}, _turn_workers={}, _managed_workers={}, **overrides)
    return authority


@pytest.fixture
def no_turn_stops(monkeypatch):
    """Isolate the cron-cancellation half of stop_authority_work/join_authority_work: the
    turn/worker enumerators belong to other tests' fixtures."""
    monkeypatch.setattr("gateway.run_runtime.stop_authority_turns", lambda *a, **k: 0)
    monkeypatch.setattr(srw, "physical_workers", lambda authority: iter(()))
    monkeypatch.setattr(srw, "executing_sessions", lambda authority: iter(()))
    # join checks these bare (count / collection), not via list(): keep the same shapes.
    monkeypatch.setattr(srw, "mutation_tasks", lambda authority: 0)
    monkeypatch.setattr(srw, "side_agents", lambda authority: [])


def test_stop_authority_work_records_the_gateway_cause(no_turn_stops):
    drained = ReasonedEvent()
    authority = _authority()
    authority._cron_cancellations["adm1"] = drained
    srw.stop_authority_work(authority, reason=_INTERRUPT_REASON_GATEWAY_RESTART)
    assert drained.is_set()
    assert drained.reason == "Gateway restarting"
    # the run-side view (worker order: operator marker first, this event second) is honest
    stop = _CombinedCancelEvent(CancelRequest("exec-absent"), drained)
    assert stop.is_set()
    assert cancel_reason(stop) == _INTERRUPT_REASON_GATEWAY_RESTART
    assert "ownership was lost" not in cancel_reason(stop)


def test_reasonless_stop_keeps_the_legacy_fallback(no_turn_stops):
    plain = threading.Event()
    authority = _authority()
    authority._cron_cancellations["adm1"] = plain
    srw.stop_authority_work(authority)
    assert plain.is_set()
    assert cancel_reason(plain) == "cron fire ownership was lost"


def test_plain_events_survive_a_reasoned_stop(no_turn_stops):
    """A plain threading.Event in the map (older/foreign transport) is still stopped —
    the cause is best-effort, the stop is not."""
    plain = threading.Event()
    authority = _authority()
    authority._cron_cancellations["adm1"] = plain
    srw.stop_authority_work(authority, reason=_INTERRUPT_REASON_GATEWAY_SHUTDOWN)
    assert plain.is_set()


def test_operator_cancel_marker_wins_over_the_drain_cause(tmp_path, monkeypatch, no_turn_stops):
    """Both sources fired: the operator's recorded reason is the first-order cause (the order
    ``gateway.session_cron.execute`` builds), the gateway cause is the fallback."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    request_cancel("exec42", reason="paper already filed")
    drained = ReasonedEvent()
    drained.set(_INTERRUPT_REASON_GATEWAY_RESTART)
    stop = _CombinedCancelEvent(CancelRequest("exec42"), drained)
    assert cancel_reason(stop) == "paper already filed"


def test_reasoned_event_latches_its_first_cause():
    """Whichever stop fires first owns the cause — same rule as managed turns: a user Stop
    that came first is not overwritten by the later gateway cause."""
    event = ReasonedEvent()
    event.set("cancelled on request")
    event.set(_INTERRUPT_REASON_GATEWAY_RESTART)
    assert event.reason == "cancelled on request"


@pytest.mark.asyncio
async def test_join_authority_work_forwards_the_cause(no_turn_stops):
    drained = ReasonedEvent()
    authority = _authority()
    authority._cron_cancellations["adm1"] = drained
    await srw.join_authority_work(authority, 0.5, reason=_INTERRUPT_REASON_GATEWAY_RESTART)
    assert drained.is_set()
    assert drained.reason == _INTERRUPT_REASON_GATEWAY_RESTART


def test_profile_stop_reason_tracks_the_runner_flags():
    from gateway.run_runtime import _profile_stop_reason
    assert _profile_stop_reason(SimpleNamespace(_restart_requested=True, _draining=True)) \
        == _INTERRUPT_REASON_GATEWAY_RESTART
    assert _profile_stop_reason(SimpleNamespace(_restart_requested=False, _draining=True)) \
        == _INTERRUPT_REASON_GATEWAY_SHUTDOWN
    reason = _profile_stop_reason(SimpleNamespace(_restart_requested=False, _draining=False))
    assert reason.startswith("Gateway stopping"), reason


def test_gateway_cause_constants_do_not_drift():
    """cron.cancellation mirrors the gateway strings for the classifier; a rename on either
    side must fail here, not silently re-introduce paging."""
    from cron.cancellation import GATEWAY_RESTART_REASON, GATEWAY_SHUTDOWN_REASON
    assert GATEWAY_RESTART_REASON == _INTERRUPT_REASON_GATEWAY_RESTART
    assert GATEWAY_SHUTDOWN_REASON == _INTERRUPT_REASON_GATEWAY_SHUTDOWN
