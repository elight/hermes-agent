"""A local wake whose receipt fails lineage validation stops forever (t_a4202026).

Incident: session ``20261006_231643_d06939`` — a root with children and a receipt whose
lineage fails the chain-step check (``local_lineage.py:34``) — was woken by 27 kanban
subscriptions every ~1.7 s. ``restore_completion_route`` suppressed the ``_ReceiptRefused``
and kept no record, ``admit_route_wake`` returned False, the synthetic-event fallback
raised a bare ``WakeNotAccepted``, and the notifier rewound forever: 15,041
``receipt refused: storage_unavailable at validate_local_lineage:34`` warnings in a day.

The stored rows behind a failed lineage validation do not change on their own (the healthy
lineage advance commits parent-end + child + receipt in ONE transaction — see
``publish_compression_child`` — so a committed store is either the old valid state or the
new valid state, never a half state). Such a refusal is final — the check ``wake.py``'s
``PERMANENT_REFUSAL_REASONS`` contract names ``refusal_proven_permanent``: the notifier
drops the subscription through its failure-drop path, one WARNING per session per
process, then quiet. A gateway restart may re-check once.

Refusals that CAN clear (``_CatchUpPending``, an unproven storage fault, drain, full
queue, busy, stale epoch) must keep rewinding and re-attempting restore exactly as today.
"""
import asyncio
import contextlib
import json
import logging
import time
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.run import GatewayRunner
from gateway.session_authority import initialize_session_authority
from gateway import wake as wake_mod
from gateway.session_controls import AuthorityConnection
from gateway.session_local import create_local_session
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway import run as gateway_run
from gateway import session_local_recovery as slr
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn
from persistence.core.errors import AuthorityRefusal
from tests.fixtures.storage_holder import policy_key, raw_holder

GONE_SID = "local-9a2da7a80000000000000000000000000000000000000000000000000000"


class DeadLocalAdapter:
    """The local adapter of a session that cannot be restored: it records the synthetic
    fallback event but never accepts it (exactly what the live gateway did every tick)."""

    def __init__(self):
        self.sent = []
        self.handled = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text})

    async def handle_message(self, event):
        self.handled.append(event)  # deliberately leaves _gateway_accepted False


async def _build_authority(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {"platform_toolsets": {"cli": []}})
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    runner = SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                             _cached_agent_for=lambda route: None, _adapter_for_source=lambda source: None)
    authority = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id="t-a4202026")
    return authority, store


def _break_lineage(store, sid):
    """Recreate the incident's store shape: the receipt claims the lineage ``[sid, child]``
    while ``sid`` (the root) was never ended. The pairwise chain-step check
    (``local_lineage.py:34``) then refuses every restore, deterministically — no healthy
    write sequence passes through this state (parent-end, child and receipt advance in one
    transaction)."""
    child = "local-deadchild-" + sid[-24:]

    def write(conn):
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        conn.execute(
            """INSERT INTO sessions(id,source,model,parent_session_id,cwd,profile_name,
                user_id,session_key,chat_id,chat_type,origin_json,started_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (child, row["source"], row["model"], sid, row["cwd"], row["profile_name"],
             row["user_id"], row["session_key"], row["chat_id"], row["chat_type"],
             row["origin_json"], time.time()))
        receipt = json.loads(conn.execute(
            "SELECT value FROM state_meta WHERE key=?", (policy_key(sid),)).fetchone()[0])
        receipt["lineage"] = [sid, child]
        receipt["entry"]["session_id"] = child
        conn.execute("UPDATE state_meta SET value=? WHERE key=?", (json.dumps(receipt), policy_key(sid)))
        conn.execute("UPDATE gateway_routing SET entry_json=? WHERE scope='' AND session_key=?",
                     (json.dumps(receipt["entry"]), receipt["entry"]["session_key"]))

    raw_holder(store.persistence)._execute_write(write)
    return child


def _counting_restore(monkeypatch, exc=None):
    """Count ``restore_local_session`` attempts; optionally refuse instead of delegating."""
    real = slr.restore_local_session
    calls = []

    def counting(authority, sid, *args, **kwargs):
        calls.append(sid)
        if exc is not None:
            raise exc
        return real(authority, sid, *args, **kwargs)

    monkeypatch.setattr(slr, "restore_local_session", counting)
    return calls


def _bare_store():
    return SimpleNamespace(lookup_by_session_key=lambda key: None,
                           _generate_session_key=lambda source: f"agent:main:local:dm:{source.chat_id}")


def _bare_authority():
    """An authority with nothing live and no routing, for the stubbed-refusal tests."""
    return SimpleNamespace(sessions={}, runner=SimpleNamespace(session_store=_bare_store()))


def _completed_local_wake_task(chat_id, mode="notify+wake"):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="wake dead", assignee="worker", session_id=chat_id)
        kb.add_comment(conn, tid, "fixture", "deliverable: none")
        kbn.add_notify_sub(conn, task_id=tid, platform="local", chat_id=chat_id,
                           chat_type="dm", delivery_mode=mode)
        kb.complete_task(conn, tid, summary="done")
        return tid
    finally:
        conn.close()


def _subs_for(tid):
    conn = kbc.connect()
    try:
        return list(kbn.list_notify_subs(conn, tid))
    finally:
        conn.close()


def _local_runner(adapter, store=None):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.LOCAL: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    # deliver_wake only consults the wake authority when the adapter is bound to a
    # runner; without this the synthetic-event fallback would swallow the refusal.
    adapter.gateway_runner = runner
    if store is not None:
        runner.session_store = store
        runner._session_key_for_source = lambda source: store._generate_session_key(source)
    return runner


def _wire(monkeypatch, authority):
    monkeypatch.setattr("gateway.session_authorities.active_authority", lambda runner: authority)
    monkeypatch.setattr("gateway.run._async_profile_runtime_scope", lambda home: contextlib.nullcontext())
    # The destination's rows EXIST in these worlds (a corrupt receipt, not a deleted
    # session): the destination-gone proof of t_28f71c8e (PR #60, a sibling lane) must
    # answer False here, so permanence can only come from this card's lineage proof —
    # never from the wrong proof. Patched only if that lane has landed in this tree.
    if hasattr(wake_mod, "destination_proven_gone"):
        monkeypatch.setattr(wake_mod, "destination_proven_gone", lambda session_id: False)


async def _run_one_notifier_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _dead_session_world(tmp_path, monkeypatch):
    """Real store, real receipt, lineage broken exactly like 20261006_231643_d06939."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "lineage.db"))
    kb.init_db()
    authority, store = asyncio.run(_build_authority(tmp_path, monkeypatch))
    connection = AuthorityConnection(authority, object(), {"user_id": "owner"})
    ref = create_local_session(authority, connection.actor, {"request_id": "dead-root", "source": "cli",
                                                             "cwd": str(tmp_path), "model": "m", "toolsets": []})
    _break_lineage(store, ref.session_id)
    # The incident's shape: boot recovery refused this receipt, so it never went live in this
    # process (the py-spy stack shows wakes going through restore_completion_route, which only
    # runs for NOT-live sessions). create_local_session left it live; a restart would not have.
    authority.sessions.pop(ref.session_id, None)
    tid = _completed_local_wake_task(ref.session_id)
    _wire(monkeypatch, authority)
    return authority, store, tid, ref.session_id


# --- the permanent case (must FAIL on main: today it rewinds forever) ----------


def test_lineage_refused_wake_drops_the_subscription_after_one_restore(tmp_path, monkeypatch):
    _authority, store, tid, sid = _dead_session_world(tmp_path, monkeypatch)
    calls = _counting_restore(monkeypatch)
    adapter = DeadLocalAdapter()
    runner = _local_runner(adapter, store)

    for _ in range(3):
        runner._running = True
        asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert calls == [sid], (
        "a receipt refused by lineage validation can never restore: it must be attempted "
        f"once per process, not {len(calls)} times"
    )
    assert _subs_for(tid) == [], "a proven-permanent refusal is terminal: drop the subscription, do not rewind forever"
    assert adapter.handled == [], "a proven-permanent refusal must not fall through to the synthetic-event path"


def test_lineage_refusal_logs_one_warning_per_session_per_process(tmp_path, monkeypatch, caplog):
    authority, store, _tid, sid = _dead_session_world(tmp_path, monkeypatch)
    calls = _counting_restore(monkeypatch)
    adapter = DeadLocalAdapter()
    runner = _local_runner(adapter, store)

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            runner._running = True
            asyncio.run(_run_one_notifier_tick(monkeypatch, runner))
        refused = [r.getMessage() for r in caplog.records
                   if "receipt refused" in r.getMessage() and sid in r.getMessage()]

    assert len(refused) == 1, f"expected exactly one receipt-refused WARNING for {sid}, got {len(refused)}"
    assert calls == [sid], "the background path must attempt the restore once, not once per tick"
    # A direct caller (a viewer's touch, startup recovery) still gets the refusal raised.
    with pytest.raises(AuthorityRefusal):
        slr.restore_local_session(authority, sid)


def test_two_subscriptions_restore_a_dead_receipt_only_once(tmp_path, monkeypatch):
    """The incident had 27 subscriptions on one dead session: the first refusal is
    memoized, every later wake is answered from it: one restore, both subs dropped."""
    _authority, store, tid_a, sid = _dead_session_world(tmp_path, monkeypatch)
    tid_b = _completed_local_wake_task(sid)
    calls = _counting_restore(monkeypatch)
    adapter = DeadLocalAdapter()
    runner = _local_runner(adapter, store)

    for _ in range(3):
        runner._running = True
        asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert calls == [sid], f"restore must be attempted once per process, got {calls}"
    assert _subs_for(tid_a) == [] and _subs_for(tid_b) == []


# --- the transient cases (pass on main AND on the branch: must keep rewinding) --


def _stubbed_refusal_world(tmp_path, monkeypatch, exc, mode="notify+wake"):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / f"stub-{type(exc).__name__}-{mode}.db"))
    kb.init_db()
    tid = _completed_local_wake_task(GONE_SID, mode=mode)
    calls = _counting_restore(monkeypatch, exc=exc)
    _wire(monkeypatch, _bare_authority())
    adapter = DeadLocalAdapter()
    return tid, calls, adapter, _local_runner(adapter, _bare_store())


def _assert_keeps_rewinding(tid, calls, adapter):
    assert calls == [GONE_SID] * 3, "a refusal that can clear must be re-attempted every tick"
    assert _subs_for(tid), "a refusal that can clear may never drop the subscription"
    assert adapter.handled, "a transient refusal still takes today's synthetic-event path"


def test_catch_up_pending_wake_keeps_rewinding_and_retrying(tmp_path, monkeypatch):
    """Compression catch-up is committing in a worker: the session may restore next tick."""
    tid, calls, adapter, runner = _stubbed_refusal_world(
        tmp_path, monkeypatch, slr._CatchUpPending("storage_unavailable"))

    for _ in range(3):
        runner._running = True
        asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    _assert_keeps_rewinding(tid, calls, adapter)


def test_bare_storage_refusal_with_no_lineage_proof_keeps_rewinding(tmp_path, monkeypatch):
    """A storage_unavailable NOT proven to come from lineage validation (disk fault,
    half delete) stays transient: permanence only on proof."""
    tid, calls, adapter, runner = _stubbed_refusal_world(
        tmp_path, monkeypatch, AuthorityRefusal("storage_unavailable"))

    for _ in range(3):
        runner._running = True
        asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    _assert_keeps_rewinding(tid, calls, adapter)


@pytest.mark.parametrize("reason", ["runtime_draining", "queue_full", "session_busy", "stale_epoch"])
def test_transient_refusal_codes_keep_rewinding_and_retrying(tmp_path, monkeypatch, reason):
    """The refusal list the wake contract says must keep rewinding: drain, full queue,
    busy session, stale epoch. None of them may be memoized or drop the subscription."""
    tid, calls, adapter, runner = _stubbed_refusal_world(
        tmp_path, monkeypatch, AuthorityRefusal(reason))

    for _ in range(3):
        runner._running = True
        asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    _assert_keeps_rewinding(tid, calls, adapter)
