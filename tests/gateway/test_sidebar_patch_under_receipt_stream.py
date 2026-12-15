"""A sidebar PATCH must not lose to the worker receipts streaming into the same session
(card t_4b7c3a01).

Evan's iPad pins died 409 ``revision_conflict`` against kanban worker sessions taking ~2
receipts/s: the fence he sends was read at ``mutation-snapshot`` seconds earlier, and every
``transcript.append`` receipt bumps ``runtime_revision``. Sidebar edits carry no lost-update
hazard, so the store now exempts them from the revision fence (the exact-retry receipt still
gives them idempotency). This is that user path end-to-end: a booted gateway, a seeded chat, a
thread writing real ``transcript.append`` receipts through a second connection on the same
``state.db`` — the shape of a worker process — and snapshot-hold-PATCH cycles that must all
land 200 while the stream runs. Before the fix the first PATCH here is a 409.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import uuid

import httpx
import pytest

from tests.gateway.test_normal_runtime_boot import control
from tests.fixtures.child_env import hermes_child_env


@pytest.mark.platforms('linux')
def test_sidebar_patch_wins_against_a_live_receipt_stream(tmp_path):
    from persistence_assembly import open_persistence, profile_scope
    from persistence.sqlite._holder import StoreHolder
    from persistence.sqlite.workers._executions import register_worker_execution
    from persistence.sqlite.workers._receipt import mutate_worker_execution
    from tests.fixtures.storage_seed import seed_messages, seed_session

    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir(mode=0o700)
    user.mkdir()
    model = {'model': {'provider': 'custom', 'default': 'm', 'base_url': 'http://127.0.0.1:1/v1'},
             'auxiliary': {'title_generation': {'enabled': False}}}
    (home / 'config.yaml').write_text(json.dumps(model))
    db = open_persistence(profile_scope(home=home))
    try:
        seed_session(db, 'pin-live', 'tui')
        seed_messages(db, 'pin-live', {'role': 'user', 'content': 'stream me'})
    finally:
        db.close()

    root = Path(__file__).resolve().parents[2]
    env = hermes_child_env(('PATH', 'LANG', 'TZ', 'TIRITH_ENABLED'))
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
               PYTHONUNBUFFERED='1')
    with (tmp_path / 'gateway.log').open('w+') as log:
        process = subprocess.Popen([sys.executable, '-m', 'gateway.run'], cwd=root, env=env,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline, descriptor = time.monotonic() + 60, {}
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    descriptor = control(home, 'identify')
                    if descriptor.get('state') == 'ready':
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(.1)
            log.seek(0)
            assert descriptor.get('state') == 'ready', (descriptor, log.read())

            db = open_persistence(profile_scope(home=home))
            try:
                epoch = db.runtime.current_epoch()
            finally:
                db.close()
            assert type(epoch) is int, 'the booted gateway never took a runtime epoch'

            # The worker: its own connection to the same state.db, a registered execution on
            # the chat, and a transcript.append every half second — the measured live rate.
            worker_conn = StoreHolder(home / 'state.db')
            register_worker_execution(worker_conn, epoch=epoch, execution_id='live-worker',
                                      session_id='pin-live', generation=0, kind='kanban',
                                      adoption_secret='***')
            stop = threading.Event()
            landed = []

            def stream():
                sequence = 0
                while not stop.is_set():
                    sequence += 1
                    mutate_worker_execution(worker_conn, epoch=epoch, execution_id='live-worker',
                                            session_id='pin-live', generation=0, sequence=sequence,
                                            operation='transcript.append',
                                            payload={'messages': [{'role': 'assistant',
                                                                   'content': f'turn {sequence}'}]})
                    landed.append(sequence)
                    stop.wait(0.5)

            streamer = threading.Thread(target=stream, daemon=True)
            streamer.start()
            try:
                with httpx.Client(base_url=descriptor['api_origin'], trust_env=False, timeout=30) as client:
                    def ticket():
                        return {'X-Hermes-Gateway-Ticket': control(
                            home, 'session-ticket', {'profile_id': str(home.resolve()), 'purpose': 'native-http',
                                                     'instance_id': descriptor['instance_id']})['ticket']}

                    edits = [('pinned', True), ('pinned', False), ('archived', True),
                             ('title', 'Stream-proof rename'), ('pinned', True), ('archived', False)]
                    for field, value in edits:
                        snapshot = client.get('/api/sessions/pin-live/mutation-snapshot', headers=ticket())
                        assert snapshot.status_code == 200, snapshot.text
                        time.sleep(0.5)  # health: allow HX013 -- the client's fence-window hold IS the behaviour under test
                        reply = client.patch('/api/sessions/pin-live', headers=ticket(), json={
                            field: value, 'request_id': uuid.uuid4().hex,
                            'expected_revision': snapshot.json()['runtime_revision']})
                        assert reply.status_code == 200, (field, value, reply.status_code, reply.text)
                    assert len(landed) >= 4, f'the receipt stream never ran: {len(landed)} receipts'
            finally:
                stop.set()
                streamer.join(10)
                worker_conn.close()
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
