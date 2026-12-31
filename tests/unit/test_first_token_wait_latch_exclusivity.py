"""One managed turn books ``first_token_wait`` exactly once (t_8583819f).

t_e4c49984 shipped two latches for the same leg, on the two turn paths that can never
both serve one turn:

* the runner latch — ``gateway/run_turn_runner.py`` ``stream_delta_cb`` observes the leg
  at the first text delta of a gateway-direct turn (lines 373-376);
* the managed latch — ``gateway/session_managed_worker.py`` ``_note_first_delta`` observes
  it at the first ``delta`` frame a worker child sends over the owner wire (line 631).

Read-only inspection says they are exclusive (a managed turn never enters
``_execute_turn``, so the runner latch is never armed; the child's own
``stream_delta_callback`` only forwards ``delta`` frames and never observes the leg).
This file turns that reading into a measured fact: one REAL managed turn — real child
process, real frame grammar, real SQLite authority — must leave the rendered textfile
exactly one ``first_token_wait`` observation booked for the turn.
"""

import asyncio
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import perf_metrics
import turn_legs


@pytest.fixture(autouse=True)
def _clean_registry():
    perf_metrics.reset()
    turn_legs.reset()
    yield
    perf_metrics.reset()
    turn_legs.reset()


def _count(leg):
    """Sum every ``_count`` line carrying this leg across all label sets (the textfile
    the node_exporter collector reads is exactly what ``render()`` returns)."""
    return sum(int(line.rsplit(" ", 1)[1])
               for line in perf_metrics.render().splitlines()
               if line.startswith("hermes_perf_turn_leg_seconds_count")
               and f'leg="{leg}"' in line)


# A worker child that speaks the real grammar end-to-end: hello + ready (boot legs) on
# birth, then after the bootstrap frame two deltas and a result, and 'finished' once the
# owner acknowledges the receipt. Same identity preamble as the real worker (psutil pid,
# birth, ancestry) so the owner's reservation verifies it for real.
CHILD = """import json, os, sys, psutil
from hermes_cli.process_identity import worker_birth
me = psutil.Process()
out = os.fdopen(os.dup(sys.stdout.fileno()), 'wb', buffering=0)
def send(frame):
    out.write((json.dumps(frame) + '\\n').encode())
send({'type': 'hello', 'pid': me.pid, 'birth': worker_birth(me),
      'ancestors': [p.pid for p in me.parents()[:3]]})
send({'type': 'ready', 'pid': me.pid, 'legs': {'imports': 0.05}})
for line in sys.stdin.buffer:
    frame = json.loads(line)
    if 'version' in frame:
        send({'type': 'delta', 'text': 'HELLO'})
        send({'type': 'delta', 'text': ' WORLD'})
        send({'type': 'result', 'result': {'final_response': 'HELLO WORLD', 'model': 'm'}})
    elif frame == {'type': 'finish'}:
        send({'type': 'finished'})
        break
"""


@pytest.mark.platforms("linux")
def test_one_managed_turn_books_first_token_wait_exactly_once(tmp_path, monkeypatch):
    """End-to-end over the real frame grammar: two deltas arrive, the leg books once.

    The second delta is part of the scenario, not decoration — a latch that failed to
    empty would count 2 here. The ``ready`` bag is read for real too: ``worker_spawn``
    (owner-timed) and ``imports`` (child-timed, ingested under the owner's labels) must
    each appear once, proving the legs frames flowed through ``_consume_legs_frame``
    and no child-side leg leaked an extra ``first_token_wait`` alongside the latch.
    """
    from gateway import session_managed_worker as managed
    from gateway.session_authority import LiveSession, SessionAuthority, admission_row
    from gateway.session_contract import SessionActor, SessionRef, Submission
    from gateway.session_policy import build_policy
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, 's', 'test')
    runner = SimpleNamespace(_draining=False, _cached_agent_for=lambda route: None,
                             _adapter_for_source=lambda source: None)
    authority = SessionAuthority(runner, profile_id='owned', instance_id='i',
                                 epoch=db.runtime.begin_epoch(instance_id='i'),
                                 persistence=open_persistence(profile_scope(home=tmp_path)))
    authority.sessions['s'] = LiveSession(
        SimpleNamespace(platform=None, user_id='human', chat_id='c'), 'route')
    actor = SessionActor('human', 'owned', frozenset({'session:submit', 'session:control'}), 'cli')
    ref = SessionRef('owned', 's')
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)

    class Child(subprocess.Popen):
        def __init__(self, args, **kw):
            super().__init__([sys.executable, '-c', CHILD], **kw)

    monkeypatch.setattr(managed.subprocess, 'Popen', Child)
    policy = build_policy({'cwd': str(tmp_path), 'model': 'm'}, {}, profile_terminal=False)

    async def scenario():
        await authority.submit(actor, Submission('turn', ref, {'text': 'go'}, 'queue'))
        row = admission_row(db.admissions.claim(epoch=authority.epoch, session_id='s'))
        authority._stamp_claim(ref, authority.sessions['s'], row)  # the drain's claim stamp
        async with asyncio.timeout(40):
            return await managed.execute_managed(authority, ref, row, policy)

    with db, authority.persistence:
        answer = asyncio.run(scenario())

    assert answer == 'HELLO WORLD', "the turn did not settle through the real grammar"
    assert _count("first_token_wait") == 1, (
        "exactly one latch must book the leg per managed turn; got:\n"
        + "\n".join(line for line in perf_metrics.render().splitlines()
                    if 'first_token_wait' in line and not line.startswith('#')))
    # One series, not a spread of label sets silently summing to 1 each.
    wait_lines = [line for line in perf_metrics.render().splitlines()
                  if line.startswith("hermes_perf_turn_leg_seconds_count")
                  and 'leg="first_token_wait"' in line]
    assert len(wait_lines) == 1, wait_lines
    assert _count("worker_spawn") == 1
    assert _count("imports") == 1


def test_both_latches_firing_together_would_double_book_and_the_pin_notices():
    """Falsifiability for the pin above: exclusivity is by routing, not by a shared lock.

    The managed side runs the product's own ``_note_first_delta``; the runner side is the
    three latch lines copied verbatim from ``run_turn_runner.py`` ``stream_delta_cb``
    (373-376, a closure over the turn's state, so it cannot be imported and fired). With
    both fire the sum is 2 — the ``== 1`` assertion above provably reddens on a
    double booking instead of passing by construction.
    """
    from gateway.session_managed_worker import _note_first_delta

    turn_legs.bind_turn(profile="evan", model="claude-opus-4-1", surface="tui_gateway")
    t0 = time.monotonic() + 0.05  # +0.05 s of simulated wait; a 0.0 s leg is a dead timer
    managed_latch: list = [t0 - 0.05]   # list[float | None]: the latch empties on use
    runner_latch: list = [t0 - 0.05]

    _note_first_delta(managed_latch)                     # the managed latch books
    assert managed_latch[0] is None                      # and empties, as designed
    if runner_latch[0] is not None:                      # run_turn_runner.py:373-376 verbatim
        turn_legs.observe("first_token_wait", time.monotonic() - runner_latch[0])
        runner_latch[0] = None

    assert _count("first_token_wait") == 2, (
        "the metric sum cannot see two bookings — the e2e pin would be vacuous")
