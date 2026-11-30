"""A wake refusal whose destination is PROVEN GONE is permanent (t_28f71c8e).

Incident t_62a6555f: an orphaned ``kanban_notify_subs`` row pointing at a deleted
session produced 8185 wake refusals in one boot. The authority refuses with
``storage_unavailable`` when the wake's local receipt is gone (the session was
deleted under it), the notifier read that as "may clear", and every tick rewound
the claim and tried again forever. The destination's store answers the question
in-memory liveness cannot: when the sessions row AND the local receipt are both
gone, the wake can never land — the refusal is permanent.

Permanence must NOT widen to refusals that can clear (``runtime_draining``,
``queue_full``, ``session_busy``, ``stale_epoch``): those stay transient even in
a gone-store world.
"""
import asyncio

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.wake import (
    WakeNotAccepted,
    deliver_wake,
    destination_proven_gone,
    refusal_proven_permanent,
)

SID = "local-9a2da7a80000000000000000000000000000000000000000000000000000"

TRANSIENT_REASONS = ["runtime_draining", "queue_full", "session_busy", "stale_epoch"]


def _make_home(tmp_path, monkeypatch, *, session_row=False, receipt=False, create=True):
    """Point the active scope at a real state.db under tmp_path with the given world."""
    from persistence_assembly import open_persistence, profile_scope
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    if not create:
        return tmp_path
    handle = open_persistence(profile_scope(home=tmp_path), eager=True)
    try:
        if session_row:
            from persistence.conversation.sessions import NewSession
            handle.sessions.create(NewSession(session_id=SID, source="local"))
        if receipt:
            from persistence.sqlite.conversation._store.local import POLICY_PREFIX
            handle.state_meta.set(POLICY_PREFIX + SID, "wake-receipt-marker")
    finally:
        handle.close()
    return tmp_path


# --- store proof -------------------------------------------------------------

def test_proven_gone_when_row_and_receipt_are_absent(tmp_path, monkeypatch):
    _make_home(tmp_path, monkeypatch)
    assert destination_proven_gone(SID) is True


def test_live_session_row_is_not_gone(tmp_path, monkeypatch):
    _make_home(tmp_path, monkeypatch, session_row=True)
    assert destination_proven_gone(SID) is False


def test_surviving_receipt_is_not_gone(tmp_path, monkeypatch):
    """Row deleted but receipt still there: a half-finished delete or a storage fault — retry."""
    _make_home(tmp_path, monkeypatch, receipt=True)
    assert destination_proven_gone(SID) is False


def test_row_and_receipt_present_is_not_gone(tmp_path, monkeypatch):
    _make_home(tmp_path, monkeypatch, session_row=True, receipt=True)
    assert destination_proven_gone(SID) is False


def test_unreadable_store_proves_nothing(tmp_path, monkeypatch):
    _make_home(tmp_path, monkeypatch, create=False)  # no state.db at all
    assert destination_proven_gone(SID) is False


def test_empty_session_id_proves_nothing(tmp_path, monkeypatch):
    _make_home(tmp_path, monkeypatch)
    assert destination_proven_gone("") is False
    assert destination_proven_gone(None) is False


# --- pure classification ------------------------------------------------------

def test_classification_storage_unavailable_needs_the_proof():
    assert refusal_proven_permanent("storage_unavailable", destination_gone=True) is True
    assert refusal_proven_permanent("storage_unavailable", destination_gone=False) is False


@pytest.mark.parametrize("reason", TRANSIENT_REASONS)
def test_classification_transient_reasons_never_permanent(reason):
    # The store proof must not widen permanence: even a gone-store world leaves
    # these transient (they describe the runtime, not the destination).
    assert refusal_proven_permanent(reason, destination_gone=True) is False


@pytest.mark.parametrize("reason", ["not_found", "invalid_params"])
def test_classification_self_permanent_reasons(reason):
    assert refusal_proven_permanent(reason) is True


def test_classification_unknown_reason_is_transient():
    assert refusal_proven_permanent("some_future_code", destination_gone=True) is False
    assert refusal_proven_permanent(None) is False


# --- deliver_wake classification on the real refusal path ---------------------

class _StubAdapter:
    """Push-capable adapter whose runner answers the authority path."""

    def __init__(self):
        self.gateway_runner = object()


def _refusing_authority(monkeypatch, reason):
    from persistence.core.errors import AuthorityRefusal

    async def raiser(*args, **kwargs):
        raise AuthorityRefusal(reason)

    monkeypatch.setattr("gateway.session_automation.admit_route_wake", raiser)


async def _wake(tmp_path, monkeypatch, reason, **world):
    _make_home(tmp_path, monkeypatch, **world)
    _refusing_authority(monkeypatch, reason)
    adapter = _StubAdapter()
    source = SessionSource(platform=Platform.LOCAL, chat_id=SID, chat_type="dm")
    with pytest.raises(WakeNotAccepted) as caught:
        await deliver_wake(adapter, text="wake up", source=source)
    return caught.value


@pytest.mark.asyncio
async def test_storage_unavailable_with_gone_destination_is_permanent(tmp_path, monkeypatch):
    exc = await _wake(tmp_path, monkeypatch, "storage_unavailable")
    assert exc.reason == "storage_unavailable"
    assert exc.permanent is True


@pytest.mark.asyncio
async def test_storage_unavailable_with_live_destination_stays_transient(tmp_path, monkeypatch):
    exc = await _wake(tmp_path, monkeypatch, "storage_unavailable", session_row=True, receipt=True)
    assert exc.reason == "storage_unavailable"
    assert exc.permanent is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", TRANSIENT_REASONS)
async def test_transient_reasons_stay_transient_even_when_destination_is_gone(
    tmp_path, monkeypatch, reason,
):
    exc = await _wake(tmp_path, monkeypatch, reason)
    assert exc.reason == reason
    assert exc.permanent is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["not_found", "invalid_params"])
async def test_self_permanent_reasons_are_permanent_on_this_path(tmp_path, monkeypatch, reason):
    exc = await _wake(tmp_path, monkeypatch, reason, session_row=True, receipt=True)
    assert exc.reason == reason
    assert exc.permanent is True
