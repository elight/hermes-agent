"""A cron beat pinned to the titled root still lands after the Bot Chat resets to a new generation.

``tools.bot_live_delivery.find_canonical_live_owner`` discovers the Bot Chat by title, walks the
COMPRESSION chain from that row, and pins what the walk answers for ``bot_relay.deliver``. A
canonical reset (``/new``, the idle/daily boundary) advances the chat to a fresh generation that
carries the route and the receipt lineage but no title — the canonical title stays on the owning
root row — and a reset is not a compression step, so the by-title walk keeps naming the dead row
for good. The door resolved the live generation every time and refused the beat with a bare
``admission_conflict``: every ``deliver: bot-chat`` cron job on such a profile failed permanently,
silently behind ``failure_deliver: local``. The door already treats a local conversation's receipt
lineage as one conversation wherever else it is asked (``follow_bot_chat``, the catalog listing,
a delete); delivering now applies the same rule: a pin naming any generation of the chat the door
resolved pins this chat, and the beat is admitted and executes on the live handle instead.
"""
import pytest

from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session
from tests.gateway import test_peer_dm_bot_chat_headless as _headless
from tests.waiting import async_wait_until

headless = _headless.headless
_local_owner = _headless._local_owner
AUTHOR = _headless.AUTHOR

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")


def _admissions(db):
    """Every admitted turn's (target, principal, status): the receipt side of a beat the door
    actually took — the refusal this file regression-tests never reaches this table."""
    from tests.fixtures.storage_holder import raw_holder
    return [tuple(r) for r in raw_holder(db)._read_all(
        'SELECT target_session_id, principal_id, status FROM session_admissions ORDER BY seq')]


async def _beat(headless, letter, session_id=None):
    """One ``deliver: bot-chat`` beat: the cron producer's own door call, optionally pinned the
    way ``find_canonical_live_owner`` pins it (*session_id*: what its by-title walk found)."""
    from gateway.session_authorities import served_profile_name
    from gateway.session_bot import deliver
    params = dict(id=letter * 32, profile=served_profile_name(headless.authority.persistence.scope.profile_dir),
                  message=f'beat {letter}', author=AUTHOR)
    if session_id is not None:
        params['session_id'] = session_id
    return await deliver(_local_owner(headless.authority), params)


async def _minted_and_reset(headless):
    """The live box's state through the real paths: a beat mints the Bot Chat, a real
    ``session.mutate`` reset advances the conversation, and Desktop then archived the old
    generation while the new one earned its first beat an auto-title."""
    db = headless.authority.persistence
    root = (await _beat(headless, 'a'))['session_id']
    await async_wait_until(lambda: len(headless.executed) == 1, timeout=10, interval=.05)
    owner = _local_owner(headless.authority)
    for _ in (0, 1):  # the beat's settlement may bump the fences between read and commit
        row = session_row(db, root)
        response = await owner.dispatch({'id': 1, 'method': 'session.mutate', 'params': dict(
            session_id=root, request_id='reset-1', expected_revision=row['runtime_revision'],
            expected_generation=row['runtime_generation'], operation='reset', payload={})})
        if 'result' in response:
            break
        assert response['error']['data']['reason'] == 'revision_conflict', response
    else:
        pytest.fail(f"reset refused: {response}")
    child = db.bindings.receipt(root).entry['session_id']
    assert child != root and session_row(db, root)['end_reason'] == 'session_reset'
    from tests.fixtures.storage_holder import raw_holder
    raw_holder(db)._execute_write(lambda conn: conn.execute('UPDATE sessions SET hidden=1 WHERE id=?', (root,)))
    raw_holder(db)._execute_write(
        lambda conn: conn.execute('UPDATE sessions SET title=? WHERE id=?', ('Monitor llmbox on port 8090', child)))
    return root, child


@pytest.mark.asyncio
async def test_a_beat_pinned_to_the_reset_generation_still_lands(headless):
    db = headless.authority.persistence
    root, child = await _minted_and_reset(headless)

    # What the producer still computes, and why: the titled row is the dead root, and the walk it
    # follows is the compression chain — a reset advanced the chat off it and the walk cannot see that.
    assert db.sessions.get_by_title('Bot Chat').session_id == root
    assert db.lineage.tip(root) == root

    record = await _beat(headless, 'b', session_id=db.lineage.tip(root))
    # The receipt tracks the logical chat, not a physical generation: the admission engine keeps
    # FIFO identity stable across resets too, so what proves the repair is that the beat is
    # ADMITTED and executed at all — before the fix this line was ``admission_conflict``.
    assert record['session_id'] == root, record
    await async_wait_until(lambda: len(headless.executed) == 2, timeout=10, interval=.05)
    assert [text for _, _, text in headless.executed] == ['beat a', 'beat b']
    await async_wait_until(
        lambda: [s for s, _, _ in _admissions(db)] == [root, root]
        and all(t == 'terminal' for _, _, t in _admissions(db)), timeout=10, interval=.05)

    # The repair is not one beat's luck: the producer pins the same dead id every beat.
    assert (await _beat(headless, 'c', session_id=root))['session_id'] == root
    await async_wait_until(lambda: len(headless.executed) == 3, timeout=10, interval=.05)
    await async_wait_until(lambda: len(_admissions(db)) == 3, timeout=10, interval=.05)
    # One conversation throughout: the reset lineage is the only chain, and it gained no fork.
    assert db.bindings.receipt(root).lineage[:2] == (root, child)


@pytest.mark.asyncio
async def test_a_pin_naming_another_conversation_is_still_refused(headless):
    from persistence.core.errors import AuthorityRefusal
    db = headless.authority.persistence
    await _minted_and_reset(headless)
    seed_session(db, 'other_local_1', 'local')  # a real, different conversation

    with pytest.raises(AuthorityRefusal) as exc:
        await _beat(headless, 'd', session_id='other_local_1')
    assert exc.value.reason == 'admission_conflict'
