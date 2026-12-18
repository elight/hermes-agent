"""Metadata edits must not lose a revision race to worker receipts (card t_4b7c3a01).

``runtime_revision`` bumps on every durable state change, including a kanban worker's
``transcript.append`` receipts (~2/s on a live session). A Vory pin is fenced against the
revision read at its mutation-snapshot, which the client may hold for seconds; today that
edit dies ``revision_conflict`` as a coin flip. The sidebar-family edits (``rename``,
``archive``, ``sidebar``) carry no lost-update hazard — every payload is an absolute value,
so two concurrent toggles are last-write-wins by nature — and their idempotency is the
exact-retry receipt (request_id + digest), not the revision fence. They commit whatever the
revision is; every other operation keeps refusing ``revision_conflict``.
"""
import threading
import time

import pytest

from persistence.core.errors import AuthorityRefusal
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.authority import _mutation
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.conversation._store.sessions import create_session, get_session
from persistence.sqlite.workers._executions import register_worker_execution
from persistence.sqlite.workers._receipt import mutate_worker_execution

STREAM_INTERVAL_S = 0.5  # ~2 receipts/s, the measured live-worker rate on Evan's pinned chats


def _mutate(holder, epoch, request_id, operation, payload, expected_revision, **extra):
    return _mutation.mutate_runtime_session(holder, epoch=epoch, principal_id='human', session_id='s',
                                            request_id=request_id, expected_revision=expected_revision,
                                            operation=operation, payload=payload, **extra)[0]


def _live_session(store, receipts=0):
    """A session with a registered worker; returns (holder, epoch, streamer connection)."""
    holder = store.holder()
    create_session(holder, 's', 'test')
    epoch = begin_runtime_epoch(holder, instance_id='boot')
    register_worker_execution(holder, epoch=epoch, execution_id='worker', session_id='s', generation=0,
                              kind='kanban', adoption_secret='private-fixture')
    worker_conn = StoreHolder(store.store_path)
    if receipts:
        _append(worker_conn, epoch, 1, receipts)
    return holder, epoch, worker_conn


def _append(holder, epoch, first_sequence, count, session_id='s'):
    """The worker's own durable write path, on its own connection: transcript receipts that
    bump ``runtime_revision`` exactly as a live agent's streamed turn does."""
    for offset in range(count):
        mutate_worker_execution(holder, epoch=epoch, execution_id='worker', session_id=session_id,
                                generation=0, sequence=first_sequence + offset,
                                operation='transcript.append',
                                payload={'messages': [{'role': 'assistant', 'content': f'turn {offset}'}]})


def _stream_receipts(holder, epoch, stop, cadence=STREAM_INTERVAL_S):
    sequence = 0
    while not stop.is_set():
        sequence += 1
        _append(holder, epoch, sequence, 1)
        stop.wait(cadence)
    return sequence


def test_pin_commits_while_worker_receipts_bump_the_revision(backend, store):
    """The card's RED: snapshot, hold ~500 ms while the worker streams receipts, PATCH the pin.

    Before the fix the pin below raises ``revision_conflict`` (the fence read up to ~2 receipts
    ago); it must instead commit — the pin is the user's verdict on a flag no receipt touches.
    """
    holder, epoch, worker_conn = _live_session(store)
    stop = threading.Event()
    try:
        stream = threading.Thread(target=_stream_receipts, args=(worker_conn, epoch, stop), daemon=True)
        stream.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and get_session(holder, 's')['runtime_revision'] == 0:
            time.sleep(0.05)
        assert get_session(holder, 's')['runtime_revision'] > 0, 'the receipt stream never landed'
        stale = get_session(holder, 's')['runtime_revision']  # the client's mutation-snapshot read
        while time.monotonic() < deadline:  # the client's fence window: a receipt lands inside it
            if get_session(holder, 's')['runtime_revision'] > stale:
                break
            time.sleep(0.05)
        else:
            pytest.fail('the receipt stream did not advance the revision inside the window')
        result = _mutate(holder, epoch, 'pin', 'sidebar', {'pinned': True}, stale)  # the RED: stale at commit
        assert result['operation'] == 'sidebar' and result['pinned'] is True
        row = get_session(holder, 's')
        assert row['pinned'] == 1
        assert row['runtime_revision'] > stale, 'worker receipts must keep bumping the shared revision'
        time.sleep(0.6)  # health: allow HX013 -- receipts must keep landing for a real interval after the pin
        assert get_session(holder, 's')['runtime_revision'] > row['runtime_revision']
    finally:
        stop.set()
        stream.join(10)
        worker_conn.close()


def test_metadata_exact_retry_replays_and_new_toggle_wins(backend, store):
    """Idempotency stays the receipt's: the retry of the pinned request returns its stored result
    even after receipts bumped the revision, while a newer request commits last-write-wins."""
    holder, epoch, worker_conn = _live_session(store, receipts=2)  # revision is 2, the client holds 0
    try:
        first = _mutate(holder, epoch, 'pin', 'sidebar', {'pinned': True}, 0)
        after_first = get_session(holder, 's')['runtime_revision']
        assert first['revision'] == after_first == 3
        assert _mutate(holder, epoch, 'pin', 'sidebar', {'pinned': True}, 0) == first
        assert get_session(holder, 's')['runtime_revision'] == after_first, 'a replay must not bump again'
        _append(worker_conn, epoch, 3, 1)  # the worker keeps streaming
        unpin = _mutate(holder, epoch, 'unpin', 'sidebar', {'pinned': False}, 0)  # stale fence, newer request
        assert unpin['pinned'] is False and get_session(holder, 's')['pinned'] == 0
    finally:
        worker_conn.close()


def test_rename_and_archive_share_the_metadata_exemption(backend, store):
    """``rename`` and ``archive`` carry the same absolute-value payloads, so receipts must not
    fence them either; both still bump the revision every other fence reads."""
    holder, epoch, worker_conn = _live_session(store, receipts=1)
    try:
        renamed = _mutate(holder, epoch, 'rename', 'rename', {'title': 'Pinned chat'}, 0)
        assert renamed['title'] == 'Pinned chat'
        archived = _mutate(holder, epoch, 'archive', 'archive', {'archived': True}, 0)
        assert archived['archived'] is True
        assert get_session(holder, 's')['runtime_revision'] == 3
    finally:
        worker_conn.close()


def test_non_metadata_mutation_still_refuses_a_stale_revision(backend, store):
    """The fence's real job, unchanged: a transcript-changing op built on a superseded revision
    still refuses ``revision_conflict`` — whether the bump came from a worker receipt or from a
    committed metadata edit (which still bumps, so pins cannot silently park a stale content edit)."""
    holder, epoch, worker_conn = _live_session(store, receipts=1)
    try:
        with pytest.raises(AuthorityRefusal, match='revision_conflict'):
            _mutate(holder, epoch, 'reset-worker', 'reset', {}, 0, expected_generation=0)
        _mutate(holder, epoch, 'pin', 'sidebar', {'pinned': True}, 0)  # the pin bumps the revision
        with pytest.raises(AuthorityRefusal, match='revision_conflict'):
            _mutate(holder, epoch, 'reset-metadata', 'reset', {}, 0, expected_generation=0)
        # The same op with the current revision still passes the fence: the refusal is the fence,
        # not the op. (The worker settles first — a delete of a busy session is ``session_busy``,
        # a different fence, checked after the revision's.)
        mutate_worker_execution(worker_conn, epoch=epoch, execution_id='worker', session_id='s',
                                generation=0, sequence=2, operation='execution.finish', payload={})
        current = get_session(holder, 's')['runtime_revision']
        deleted = _mutate(holder, epoch, 'delete-now', 'delete', {}, current, expected_generation=0)
        assert 's' in deleted['deleted_ids']
    finally:
        worker_conn.close()


def test_receipt_retry_never_double_bumps_under_the_metadata_exempt_path(backend, store):
    """Receipts keep their own exact-retry semantics (the bump is per first commit), and the
    revision they drive still fences content ops at exactly that value."""
    holder, epoch, worker_conn = _live_session(store)
    try:
        before = get_session(holder, 's')['runtime_revision']
        _append(worker_conn, epoch, 1, 1)
        mid = get_session(holder, 's')['runtime_revision']
        assert mid == before + 1
        _append(worker_conn, epoch, 1, 1)  # the exact (execution, sequence, digest) retry
        assert get_session(holder, 's')['runtime_revision'] == mid, 'a replayed receipt must not bump again'
        with pytest.raises(AuthorityRefusal, match='revision_conflict'):
            _mutate(holder, epoch, 'reset', 'reset', {}, before, expected_generation=0)
    finally:
        worker_conn.close()


@pytest.mark.integration
def test_soak_metadata_edits_never_conflict_under_a_receipt_stream(backend, store):
    """Acceptance soak (card t_4b7c3a01): ≥60 s of pins/archives/renames against a session whose
    worker streams ~2 receipts/s. Zero ``revision_conflict``; the stream keeps flowing throughout."""
    holder, epoch, worker_conn = _live_session(store)
    stop = threading.Event()
    conflicts = 0
    try:
        stream = threading.Thread(target=_stream_receipts, args=(worker_conn, epoch, stop), daemon=True)
        stream.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and get_session(holder, 's')['runtime_revision'] == 0:
            time.sleep(0.05)
        assert get_session(holder, 's')['runtime_revision'] > 0, 'the receipt stream never landed'
        receipt_first = get_session(holder, 's')['runtime_revision']
        attempts = 0
        deadline = time.monotonic() + 60.0
        flags = [('sidebar', {'pinned': True}), ('sidebar', {'pinned': False}),
                 ('archive', {'archived': True}), ('archive', {'archived': False})]
        index = 0
        while time.monotonic() < deadline:
            operation, payload = flags[index % len(flags)]
            index += 1
            stale = get_session(holder, 's')['runtime_revision']  # snapshot
            time.sleep(0.4)  # health: allow HX013 -- the client's fence-window hold IS the behaviour under test
            attempts += 1
            try:
                _mutate(holder, epoch, f'{operation}-{index}', operation, payload, stale)
            except AuthorityRefusal as exc:
                conflicts += 1
                assert exc.reason != 'revision_conflict', \
                    f'{operation} lost revision race {conflicts}/{attempts} (attempt {attempts})'
    finally:
        stop.set()
        stream.join(10)
        worker_conn.close()
    stop_revision = get_session(holder, 's')['runtime_revision']
    assert attempts >= 60, f'soak must keep trying edits (made {attempts})'
    assert stop_revision - receipt_first > 40, f'the receipt stream stalled: {stop_revision - receipt_first} receipts in the soak'
    assert conflicts == 0
