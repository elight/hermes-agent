"""One INFO line at gateway admission carrying the ws receipt ``corr`` (t_23753f55).

The receipt side (``tui_gateway.ws``) logs when the frame lands on the socket; this side
logs when the authority answers ``prompt.submit`` with its admission receipt (id + status).
The two lines share the ``_ws_corr`` id, so the voice lane's 11.7 s dead gap (wiki
voice-gap-server-side-2026-12-09 fix 3) splits into renderer / ws-hop + dispatch queue /
turn-build. ``dispatch`` consumes the stamped key at its door: the closed canonical
contract, the handlers' param sets and the stored admission payload never see it, and a
client-supplied one refuses as an unknown key.
"""
import logging

import pytest

from tests.gateway.test_surface_admission import _authority


@pytest.mark.asyncio
async def test_admitted_submit_logs_one_line_with_the_ws_corr(tmp_path, monkeypatch, caplog):
    from gateway.session_controls import AuthorityConnection

    async def answer(event):
        return 'ok'
    authority = await _authority(tmp_path, monkeypatch, answer)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    caplog.set_level(logging.INFO, logger='gateway.session_controls')
    try:
        await connection.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 's'}})
        reply = await connection.dispatch({'id': 2, 'method': 'prompt.submit',
                                           '_ws_corr': 'ab12cd34ef', 'params': {
            'session_id': 's', 'submission_id': 'spoken', 'text': "what's the weather"}})
        assert reply['result']['status'] == 'queued', reply
        assert '_ws_corr' not in reply['result']
        await authority.sessions['s'].task
    finally:
        await connection.close()

    admitted = [r for r in caplog.records
                if r.name == 'gateway.session_controls' and 'prompt.submit admitted' in r.getMessage()]
    assert len(admitted) == 1, caplog.text
    line = admitted[0].getMessage()
    assert 'corr=ab12cd34ef' in line, 'the admission line must repeat the ws receipt id'
    assert 'session=s' in line
    assert f"admission={reply['result']['admission_id']}" in line
    assert 'status=queued' in line
    assert "what's the weather" not in line, "the user's words never ride the log line"

    # The private receipt key never reaches the stored admission payload.
    rows = {row.request_id: row for row in
            authority.persistence.admissions.list(session_id='s', pending_only=False)}
    assert '_ws_corr' not in rows['spoken'].payload


@pytest.mark.asyncio
async def test_submit_without_a_corr_still_logs_with_the_placeholder(tmp_path, monkeypatch, caplog):
    """Admissions that never rode a stamped ws frame (REST, hosted-room ingress in tests)
    keep the same line shape with ``corr=-`` — the observer is never silent."""
    from gateway.session_controls import AuthorityConnection

    async def answer(event):
        return 'ok'
    authority = await _authority(tmp_path, monkeypatch, answer)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    caplog.set_level(logging.INFO, logger='gateway.session_controls')
    try:
        await connection.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 's'}})
        reply = await connection.dispatch({'id': 2, 'method': 'prompt.submit', 'params': {
            'session_id': 's', 'submission_id': 'plain', 'text': 'hello'}})
        assert reply['result']['status'] == 'queued', reply
        await authority.sessions['s'].task
    finally:
        await connection.close()

    admitted = [r for r in caplog.records
                if r.name == 'gateway.session_controls' and 'prompt.submit admitted' in r.getMessage()]
    assert len(admitted) == 1 and 'corr=-' in admitted[0].getMessage()


@pytest.mark.asyncio
async def test_client_supplied_corr_refuses_as_unknown_key(tmp_path, monkeypatch, caplog):
    """The ws read loop is the key's only producer (it stamps AFTER parse, overwriting any
    client value), so nothing on this door may accept a hand-supplied one: the closed
    canonical contract refuses it and no admission happens."""
    from gateway.session_controls import AuthorityConnection

    async def answer(event):
        return 'ok'
    authority = await _authority(tmp_path, monkeypatch, answer)
    connection = AuthorityConnection(authority, object(), {'user_id': 'owner'})
    caplog.set_level(logging.INFO, logger='gateway.session_controls')
    try:
        await connection.dispatch({'id': 1, 'method': 'session.resume', 'params': {'session_id': 's'}})
        reply = await connection.dispatch({'id': 2, 'method': 'prompt.submit', 'params': {
            'session_id': 's', 'submission_id': 'forged', 'text': 'hello',
            '_ws_corr': 'deadbeef00'}})
        assert reply['error']['data']['reason'] == 'invalid_params', reply
        assert not [r for r in caplog.records
                    if r.name == 'gateway.session_controls' and 'prompt.submit admitted' in r.getMessage()]
    finally:
        await connection.close()
