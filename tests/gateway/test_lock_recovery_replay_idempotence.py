"""Ingest delivery is idempotent per event id across a session rotation (t_b720aa06).

When a long state.db writer jams the gateway (the 2026-12-12 convoy: a routing
``replace_routing_entries`` hold of 176 s), the ingest path re-submits events after the lock
clears. An event that was already delivered — admitted, run, or answered — must stay delivered:
a redelivery that resolves the route to the fresh session a compression-exhaustion reset created
must be dropped, never admitted as a sibling turn that re-answers a closed problem and lands a
duplicate receipt in the user's thread (Evan's already-answered 18:52Z/18:53Z REQUESTS messages,
re-delivered into fresh sessions at 19:00-19:24Z).

A row that answered no one is NOT a delivery: a settled ``failed`` redelivery still admits on the
fresh session, so the deliberate retry semantics (transient failure -> next delivery retries) hold.

Real GatewayRunner, DiscordAdapter, SessionAuthority and drain over SQLite (the shared native-FIFO
fixture); the turn is a stand-in.
"""
import pytest

from gateway.session_contract import SessionRef
from gateway.session_ingress import admit_message
from gateway.session_ingress_context import native_callback
from hermes_constants import get_hermes_home
from persistence.core.errors import AuthorityRefusal
from tests.gateway import test_native_fifo_context_exhaustion as fifo

_admit = fifo._admit
native_fifo = fifo.native  # the shared real-authority fixture, registered here under its own name


@pytest.mark.asyncio
async def test_redelivered_answered_event_does_not_resurrect_on_the_rotated_session(native_fifo, monkeypatch):
    native = native_fifo
    """Answered event + rotation + redelivery: dropped, no new admission, no second receipt.

    A is answered on the old session; B's turn exhausts context and the auto-reset rotates the
    route onto a fresh session. The transport then redelivers A minutes later — exactly the
    lock-recovery replay of the incident. The redelivery must not become a sibling turn.
    """
    from gateway.session_results import execution_result
    runner, authority, db = native.runner, native.authority, native.authority.persistence

    answered = {}
    executed = []

    async def turn(event, source, session_key, run_generation):
        entry = runner.session_store.lookup_by_session_key(session_key)
        executed.append(event.text)
        captured = execution_result.get()
        if event.text == "rotator":
            result = {"failed": True, "compression_exhausted": True, "messages": []}
            captured["result"] = result
            _, new_entry = await runner._hmwa_compression_exhaustion_reset(
                result, "context exhausted", entry, session_key, source)
            answered["fresh"] = new_entry.session_id
        else:
            captured["result"] = {"final_response": "reply", "messages": []}
        return "reply"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    a_event, a_admission = await _admit(native, "answered")
    await authority._drain(a_admission.ref)
    old = a_admission.ref.session_id
    assert executed == ["answered"]

    _b_event, b_admission = await _admit(native, "rotator")
    await authority._drain(b_admission.ref)
    fresh = answered["fresh"]
    assert fresh != old
    if fresh in authority.sessions:
        await authority._drain(SessionRef(authority.profile_id, fresh))

    rows_old = [(r.request_id, r.status, r.outcome)
                for r in db.admissions.list(session_id=old, pending_only=False)]
    assert ("answered", "terminal", "completed") in rows_old

    # The redelivery: the SAME event id, routed onto the fresh session after the rotation.
    with pytest.raises(AuthorityRefusal, match="already_delivered"):
        await _admit(native, "answered", a_event)
    assert [(r.request_id, r.status)
            for r in db.admissions.list(session_id=fresh, pending_only=False)] == []
    await authority._drain(SessionRef(authority.profile_id, fresh))
    assert executed == ["answered", "rotator"], "the redelivered event resurrected a sibling turn"


@pytest.mark.asyncio
async def test_redelivered_failed_event_still_retries_on_the_rotated_session(native_fifo, monkeypatch):
    native = native_fifo
    """A turn that answered no one keeps its retry: the failed redelivery admits on the fresh
    session and runs there once. The gate drops delivered events, never owed ones."""
    from gateway.session_results import execution_result
    runner, authority, db = native.runner, native.authority, native.authority.persistence

    fresh, executed = {}, []

    async def turn(event, source, session_key, run_generation):
        entry = runner.session_store.lookup_by_session_key(session_key)
        executed.append(event.text)
        captured = execution_result.get()
        result = {"failed": True, "compression_exhausted": True, "messages": []}
        captured["result"] = result
        _, new_entry = await runner._hmwa_compression_exhaustion_reset(
            result, "context exhausted", entry, session_key, source)
        fresh["sid"] = new_entry.session_id
        return "copy"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    event, admission = await _admit(native, "flaky")
    await authority._drain(admission.ref)
    old, new = admission.ref.session_id, fresh["sid"]
    rows_old = [(r.request_id, r.status, r.outcome)
                for r in db.admissions.list(session_id=old, pending_only=False)]
    assert ("flaky", "terminal", "failed") in rows_old, rows_old

    # Redelivery of the FAILED event after the rotation: owed a retry, so it admits on the fresh
    # session and runs once more.
    _retry, retry_admission = await _admit(native, "flaky", event)
    assert retry_admission.ref.session_id != old or retry_admission.admission_id != admission.admission_id
    if new in authority.sessions:
        await authority._drain(SessionRef(authority.profile_id, new))
    assert executed.count("flaky") == 2, executed


@pytest.mark.asyncio
async def test_ingress_drops_the_resurrecting_redelivery_silently(native_fifo, monkeypatch):
    native = native_fifo
    """``admit_message`` (the delivery door the inbound handler uses) turns the refusal into a
    silent None — no notice, no second receipt, log only."""
    from gateway.session_results import execution_result
    runner, authority = native.runner, native.authority

    fresh = {}

    async def turn(event, source, session_key, run_generation):
        entry = runner.session_store.lookup_by_session_key(session_key)
        captured = execution_result.get()
        if event.text == "rotator":
            result = {"failed": True, "compression_exhausted": True, "messages": []}
            captured["result"] = result
            _, new_entry = await runner._hmwa_compression_exhaustion_reset(
                result, "context exhausted", entry, session_key, source)
            fresh["sid"] = new_entry.session_id
        else:
            captured["result"] = {"final_response": "reply", "messages": []}
        return "reply"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    a_event, a_admission = await _admit(native, "answered")
    await authority._drain(a_admission.ref)
    _b, b_admission = await _admit(native, "rotator")
    await authority._drain(b_admission.ref)

    with native_callback(runner, a_event, get_hermes_home()):
        assert await admit_message(authority, a_event) is None