"""The warm spare process (agent/warm_worker.py, t_28a431d3): binding, single-use take, refusal.

Real subprocesses speaking the real frame grammar on pipes — the contract the pool relies on:
hello -> warm-init (bind) -> warm-ready (digest) -> [ping/pong] -> {warm-quit: exit 0 |
matching bootstrap: run | mismatched bootstrap: die without running}. A spare never re-binds:
a take whose frozen config differs from the binding must exit, not execute.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agent.managed_worker import ACTIVITY_FRAME, encode_frame, read_frame
from agent.warm_worker import config_sha
from tests.gateway.fixtures.local_recovery_probe import child_env

ROOT = Path(__file__).resolve().parents[2]


def _home(tmp_path):
    home = tmp_path / 'profile'
    home.mkdir(mode=0o700, parents=True)
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False},
        'model': {'default': 'warm-probe'},
        'plugins': {'enabled': []},
        'auxiliary': {'title_generation': {'enabled': False}},
    }), encoding='utf-8')
    return home


def _spawn(home, extra_env=None):
    env = {**child_env(), **(extra_env or {}), 'HERMES_HOME': str(home), 'HOME': str(home)}
    return subprocess.Popen([sys.executable, '-m', 'agent.warm_worker', '--home', str(home)],
                            cwd=str(ROOT), stdin=subprocess.PIPE, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True, close_fds=True)


def read_frame_timeout(stream, seconds):
    # a warm-ready only lands after the pre-imports; the grammar itself is blocking
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        import select
        if select.select([stream], [], [], 0.5)[0]:
            return read_frame(stream)
    raise TimeoutError('warm-ready frame missed')


def _bootstrap_frame(home, pid, birth, config_json):
    return {'version': 1, 'home': str(home), 'api_key': None, 'text': 'hello', 'route': 'custom',
            'user_id': 'user', 'chat_id': 'chat', 'turn_author': None,
            'safe_mode': False, 'ignore_user_config': False,
            'scope': {'profile_id': str(home), 'session_id': 'warmtest', 'execution_id': 'e1',
                      'generation': 1, 'pid': pid, 'birth': birth, 'secret': 'x' * 32, 'epoch': 'e'},
            'policy': {'config_json': config_json}}


@pytest.mark.platforms("linux")
def test_warm_spare_binds_ready_pings_and_quits_clean(tmp_path):
    home = _home(tmp_path)
    proc = _spawn(home)
    try:
        hello = read_frame(proc.stdout)
        assert hello['type'] == 'hello' and hello['pid'] == proc.pid
        binding = json.loads((home / 'config.yaml').read_text())
        proc.stdin.write(encode_frame({'type': 'warm-init', 'home': str(home),
                                       'config_json': json.dumps(binding)}))
        proc.stdin.flush()
        ready = read_frame_timeout(proc.stdout, 120)
        assert ready == {'type': 'warm-ready', 'pid': proc.pid,
                         'config_sha': config_sha(binding), 'imports_s': ready['imports_s']}
        proc.stdin.write(encode_frame({'type': 'warm-ping'}))
        proc.stdin.flush()
        assert read_frame(proc.stdout) == {'type': 'warm-pong', 'pid': proc.pid}
        proc.stdin.write(encode_frame({'type': 'warm-quit'}))
        proc.stdin.flush()
        assert proc.wait(timeout=30) == 0  # drained spare: exit 0, never a signal death (exit-130 class)
    finally:
        proc.kill()


@pytest.mark.platforms("linux")
def test_warm_spare_refuses_a_take_whose_config_drifted(tmp_path):
    """The second lock: even if an owner sent a mismatched frame, the spare must exit without
    executing the turn. The proof is the error frame plus a non-zero exit and no ready frame."""
    home = _home(tmp_path)
    proc = _spawn(home)
    try:
        hello, _ = None, None
        hello = read_frame(proc.stdout)
        proc.stdin.write(encode_frame({'type': 'warm-init', 'home': str(home),
                                       'config_json': json.dumps({'a': 1})}))
        proc.stdin.flush()
        ready = read_frame_timeout(proc.stdout, 120)
        assert ready['config_sha'] == config_sha({'a': 1})
        drifted = _bootstrap_frame(home, proc.pid, hello['birth'], json.dumps({'a': 2}))
        proc.stdin.write(encode_frame(drifted))
        proc.stdin.flush()
        error = read_frame_timeout(proc.stdout, 30)
        assert error['type'] == 'error'
        code = proc.wait(timeout=30)
        assert code != 0
        assert b'warm_spare_rebinding_refused' in proc.stderr.read()
    finally:
        proc.kill()


@pytest.mark.platforms("linux")
def test_warm_spare_dies_on_bad_binding_grammar_or_home_mismatch(tmp_path):
    cases = [('homeother', {'type': 'warm-init', 'home': '/nonexistent-other', 'config_json': '{}'}),
             ('nofields', {'type': 'warm-init', 'config_json': '{}'})]
    for name, bad in cases:
        home = _home(tmp_path / name)
        proc = _spawn(home)
        try:
            read_frame(proc.stdout)  # hello
            proc.stdin.write(encode_frame(bad))
            proc.stdin.flush()
            error = read_frame_timeout(proc.stdout, 30)
            assert error['type'] == 'error'
            assert proc.wait(timeout=30) != 0
        finally:
            proc.kill()


@pytest.mark.platforms("linux")
def test_warm_take_emits_the_exact_cold_worker_frame_grammar(tmp_path):
    """Grammar contract (t_e4c49984): after the assignment a warm spare speaks the cold
    worker's frame sequence verbatim — ``ready`` (with its boot legs) first, the settlement
    frames in cold order (``legs`` before ``result``), ``finished`` last.

    The net compares two real processes running the same assignment: if either path
    reorders, adds, or drops a frame (e.g. a future warm shortcut skips the ``legs``
    frame), the sequences diverge here. ``activity`` heartbeats are timing noise and are
    filtered from both sides; frame *types* are what the owner's reader sequences on.
    """
    home = _home(tmp_path)
    config_json = json.dumps(json.loads((home / 'config.yaml').read_text()))

    def collect(proc, birth):
        proc.stdin.write(encode_frame(_bootstrap_frame(home, proc.pid, birth, config_json)))
        proc.stdin.flush()
        types = []
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            try:
                frame = read_frame_timeout(proc.stdout, 60)
            except EOFError:
                raise AssertionError(f'worker died mid-turn without a terminal frame: {types}')
            kind = frame['type']
            if kind == ACTIVITY_FRAME['type']:
                continue
            types.append(kind)
            if kind in ('error', 'finished'):
                return types
        raise TimeoutError(f'no terminal frame within budget; got {types}')

    env = {**child_env(), 'HERMES_HOME': str(home), 'HOME': str(home)}
    cold = subprocess.Popen([sys.executable, '-m', 'agent.managed_worker'], cwd=str(ROOT),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env,
                            start_new_session=True, close_fds=True)
    warm = _spawn(home)
    try:
        cold_birth = read_frame(cold.stdout)['birth']
        warm_hello = read_frame(warm.stdout)
        assert warm_hello['type'] == 'hello'
        warm.stdin.write(encode_frame({'type': 'warm-init', 'home': str(home),
                                       'config_json': config_json}))
        warm.stdin.flush()
        assert read_frame_timeout(warm.stdout, 120)['type'] == 'warm-ready'
        cold_seq = collect(cold, cold_birth)
        warm_seq = collect(warm, warm_hello['birth'])
        assert warm_seq == cold_seq, (
            f'warm turn diverged from the cold worker grammar: warm={warm_seq} cold={cold_seq}')
    finally:
        cold.kill()
        warm.kill()


@pytest.mark.platforms("linux")
def test_idle_spare_exits_clean_when_the_owner_pipe_closes(tmp_path):
    """Gateway hard-death or pool discard closes the pipe: an idle spare that owes no session
    exits 0 (never lingers, never signal-dies)."""
    home = _home(tmp_path)
    proc = _spawn(home)
    read_frame(proc.stdout)  # hello
    proc.stdin.write(encode_frame({'type': 'warm-init', 'home': str(home),
                                   'config_json': json.dumps({'a': 1})}))
    proc.stdin.flush()
    read_frame_timeout(proc.stdout, 120)
    proc.stdin.close()
    assert proc.wait(timeout=30) == 0
