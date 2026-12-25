"""kanban-gate-pager — every gate event that waits on Evan reaches Matrix.

Kanban card ``t_89330a9a``. The approval-mention audit
(``analyses/matrix-approval-mention-audit-2026-11-28``) found 173 of 185 gate
events never reached Matrix: the gateway notifier is subscription-gated and
silent by design on ``needs_input`` blocks and ``gave_up``. This plugin pages
Evan directly — line 1 is the bare ``@evan`` MXID so the real ``m.mentions``
field fires the phone — once per card per gate entry.

The plugin subscribes to ``on_kanban_dispatch_tick`` (fires in the dispatcher
process, once per board, strictly after the dispatch lock is released) and
scans ``task_events`` past a persisted watermark. Pages are enqueued to a
durable delivery queue (``plugin-data/kanban-gate-pager/pending.json``) and
sent by the pager's own worker thread — a failed send is retried, not dropped,
and the dispatcher thread is never blocked by a subprocess. These tests drive
the real hook through ``invoke_hook`` with the same kwargs ``dispatch_once``
passes, and capture the Matrix send by pointing ``hermes_bin`` at a stub
executable that records argv + the message body. No network, no real CLI.

The stub consults a mode file (``$HERMES_HOME/stub_mode``) before each send:
``fail`` answers like a down homeserver (error JSON, exit 1), ``sleep <n>``
stalls for n seconds before answering, anything else succeeds. Capture lines
carry ``ok`` so tests can tell delivered pages from failed attempts apart.

``settle()`` waits for the durable queue to empty; every test that expects a
page calls it before counting sends.

GREEN — the plugin is installed into a temp home and loaded by real discovery::

    scripts/run_tests.sh tests/plugins/test_kanban_gate_pager.py

RED — the same file with the plugin's directory renamed aside, so nothing
subscribes to ``on_kanban_dispatch_tick`` and no page is ever sent::

    mv local-plugins/kanban-gate-pager{,.off}
    scripts/run_tests.sh tests/plugins/test_kanban_gate_pager.py
    mv local-plugins/kanban-gate-pager{.off,}
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.lifecycle import invoke_hook

PLUGIN_SRC = Path(__file__).resolve().parents[2] / "local-plugins" / "kanban-gate-pager"
PLUGIN_NAME = "kanban-gate-pager"
BOARD = "default"

EVAN = "@evan:llmbox.tail291e4.ts.net"
ROOM = "!TESTROOM"


# ---------------------------------------------------------------- fixtures --

@pytest.fixture(autouse=True)
def pager_plugin(_hermetic_environment, tmp_path) -> Iterator[bool]:
    """Install the plugin into this test's home and load it through real discovery.

    The config points ``hermes_bin`` at a stub executable (same interpreter the
    tests run on) that appends one JSON line per send to ``sends.jsonl`` in the
    temp home, so the tests assert on argv and the exact message body without
    ever touching Matrix. Backoff and poll are dialed to fractions of a second
    so retry tests do not sleep in real retry time.
    """
    home = Path(os.environ["HERMES_HOME"])
    capture = home / "sends.jsonl"
    mode = home / "stub_mode"

    stub_py = home / "hermes_stub.py"
    # The capture and mode paths are baked into the stub rather than passed
    # through the environment: the plugin spawns the stub with a plain
    # environment, exactly as production spawns `hermes`, so the stub must be
    # self-contained.
    stub_py.write_text(
        "import json, sys, time\n"
        "args = sys.argv[1:]\n"
        "body = ''\n"
        "if '--file' in args:\n"
        "    with open(args[args.index('--file') + 1], encoding='utf-8') as f:\n"
        "        body = f.read()\n"
        f"mode = ''\n"
        f"try:\n"
        f"    mode = open({str(mode)!r}, encoding='utf-8').read().strip()\n"
        f"except OSError:\n"
        f"    pass\n"
        "if mode.startswith('sleep'):\n"
        "    time.sleep(float(mode.split()[1]) if len(mode.split()) > 1 else 4.0)\n"
        "ok = mode != 'fail'\n"
        f"with open({str(capture)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'argv': args, 'body': body, 'ok': ok}) + '\\n')\n"
        "if not ok:\n"
        "    print(json.dumps({'error': 'matrix down'}))\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'message_id': '$stub_event', 'mirrored': True}))\n",
        encoding="utf-8",
    )
    stub = home / "hermes-stub"
    stub.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{stub_py}" "$@"\n', encoding="utf-8"
    )
    stub.chmod(0o755)
    os.environ["GATE_PAGER_CAPTURE"] = str(capture)  # the tests' own handle on it
    os.environ["GATE_PAGER_MODE"] = str(mode)

    if not PLUGIN_SRC.is_dir():
        yield False
        return

    shutil.copytree(PLUGIN_SRC, home / "plugins" / PLUGIN_NAME)
    (home / "config.yaml").write_text(
        "plugins:\n"
        "  enabled:\n"
        "    - kanban-gate-pager\n"
        "  disabled: []\n"
        "kanban:\n"
        "  gate_pager:\n"
        f"    hermes_bin: {stub}\n"
        "    send_profile: ops\n"
        f'    room: "{ROOM}"\n'
        "    retry_backoff_seconds: 0.2\n"
        "    poll_seconds: 0.2\n",
        encoding="utf-8",
    )
    from hermes_cli.plugins import discover_plugins, has_hook

    discover_plugins(force=True)
    assert has_hook("on_kanban_dispatch_tick"), (
        "the plugin did not load — the rest would be a false green"
    )
    yield True


@pytest.fixture
def board(_hermetic_environment) -> Path:
    """A fresh default-board DB, with the pager's first-sight watermark seeded.

    The prime tick mirrors a deploy onto a quiet board: history is never
    paged retroactively, but every gate event committed after this point is.
    """
    db_path = kb.kanban_db_path(BOARD)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
    kb.init_db(board=BOARD)
    tick()
    assert sends() == [], "the prime tick must not page"
    return db_path


# ------------------------------------------------------------------ helpers --

def tick(board: str = BOARD) -> float:
    """Fire the real hook with the kwargs ``dispatch_once`` passes after the
    lock. Returns the wall-clock seconds the hook took (delivery must not ride
    on this thread)."""
    start = time.monotonic()
    invoke_hook(
        "on_kanban_dispatch_tick",
        board=board,
        profile_name="test",
        dry_run=False,
        outcome="ok",
        result=None,
    )
    return time.monotonic() - start


def sends() -> list[dict]:
    capture = Path(os.environ["GATE_PAGER_CAPTURE"])
    if not capture.exists():
        return []
    return [json.loads(line) for line in capture.read_text(encoding="utf-8").splitlines() if line.strip()]


def ok_sends() -> list[dict]:
    """Sends the stub answered with a ``message_id`` — delivered pages."""
    return [s for s in sends() if s.get("ok")]


def set_stub_mode(mode: str) -> None:
    Path(os.environ["GATE_PAGER_MODE"]).write_text(mode, encoding="utf-8")


def pending() -> list[dict]:
    """The durable delivery queue as it sits on disk."""
    path = Path(os.environ["HERMES_HOME"]) / "plugin-data" / PLUGIN_NAME / "pending.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def wait_until(pred: Callable[[], bool], timeout: float = 30.0, what: str = "") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError(f"condition not met within {timeout}s: {what}")


def settle(timeout: float = 30.0) -> None:
    """Wait until the durable queue is empty: every enqueued page has been
    delivered and removed. Deterministic — removal is the queue's final durable
    step, so once it is empty no further send for those pages can follow."""
    wait_until(lambda: pending() == [], timeout=timeout, what="durable delivery queue to drain")


def _conn() -> sqlite3.Connection:
    """The board connection the kernel itself uses (row factory, pragmas)."""
    from hermes_cli import kanban_db_connect as kbc

    return kbc.connect(board=BOARD)


def make_task(title: str) -> str:
    conn = _conn()
    try:
        return kb.create_task(conn, title=title, assignee="code-monkey")
    finally:
        conn.close()


def raw_event(task_id: str, kind: str, payload: dict) -> None:
    """Append one event the way the breaker / review path does (same table)."""
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
            "VALUES (?, NULL, ?, ?, ?)",
            (task_id, kind, json.dumps(payload), int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()


def block(task_id: str, *, kind: Optional[str], reason: str) -> None:
    conn = _conn()
    try:
        assert kb.block_task(conn, task_id, reason=reason, kind=kind)
    finally:
        conn.close()


# ------------------------------------------------------------------- tests --

def test_needs_input_block_pages_once_with_mention_title_id_board_reason(board):
    """Card blocked with kind needs_input -> exactly one Matrix send whose
    line 1 is the bare mention and whose body carries title, id, board and reason."""
    title = "Back up the Postgres instances before the disk fills"
    task_id = make_task(title)
    block(task_id, kind="needs_input", reason="Which retention window do you want for the dumps?")

    tick()
    settle()

    pages = ok_sends()
    assert len(pages) == 1, f"expected exactly one page, got {len(pages)}"
    body = pages[0]["body"]
    lines = body.splitlines()
    assert lines[0] == EVAN, "line 1 must be the bare full-MXID mention, nothing else"
    assert title in body
    assert task_id in body
    assert BOARD in body
    assert "Default" in body  # board display name (synthesised from the slug)
    assert "Which retention window do you want for the dumps?" in body
    argv = pages[0]["argv"]
    assert argv[:3] == ["-p", "ops", "send"]
    assert f"matrix:{ROOM}" in argv
    assert "--json" in argv


def test_gave_up_pages_once(board):
    """The breaker parking a card (gave_up) pages Evan the same way."""
    title = "Reindex the analytics table"
    task_id = make_task(title)
    # Exactly what _record_task_failure trips: gave_up event + blocked status.
    raw_event(
        task_id,
        "gave_up",
        {
            "failures": 3,
            "effective_limit": 3,
            "limit_source": "default",
            "error": "worker exited 1 before claiming",
            "trigger_outcome": "crashed",
            "retry_status": "exhausted",
        },
    )
    conn = _conn()
    try:
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (task_id,))
        conn.commit()
    finally:
        conn.close()

    tick()
    settle()

    pages = ok_sends()
    assert len(pages) == 1
    body = pages[0]["body"]
    assert body.splitlines()[0] == EVAN
    assert title in body
    assert task_id in body
    assert BOARD in body
    assert "gave up" in body.lower()
    assert "worker exited 1 before claiming" in body


def test_reblocked_by_respawn_guard_every_tick_does_not_page_again(board):
    """One page per card per gate entry, not one per tick.

    The respawn guard appends its own ``respawn_guarded`` events while the card
    stays parked; repeated ticks must never re-page that entry.
    """
    task_id = make_task("Rotate the signing keys")
    block(task_id, kind="needs_input", reason="Which vault holds the current key?")

    tick()
    settle()
    assert len(ok_sends()) == 1

    for _ in range(3):
        raw_event(task_id, "respawn_guarded", {"reason": "infrastructure_cooldown"})
        tick()
        settle()
    assert len(ok_sends()) == 1, "a parked card must not re-page on later ticks"


def test_dependency_block_does_not_page(board):
    """A card waiting on another card is not waiting on Evan."""
    parent = make_task("Provision the new volume")
    child = make_task("Move the dumps onto the new volume")
    # The edge a running child cannot take retroactively through link_tasks
    # (same row the kernel writes): the worker of the child hits the wall and
    # blocks with kind=dependency, exactly like a kanban_block call would.
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (parent, child)
        )
        conn.commit()
        assert kb.block_task(conn, child, reason="waiting on the volume", kind="dependency")
    finally:
        conn.close()

    tick()
    settle()

    assert sends() == [], "dependency waits must never page"


def test_transient_and_capability_blocks(board):
    """``capability`` is a human gate and pages; ``transient`` is not and does not."""
    task_id = make_task("Deploy the fleet plugin")
    block(task_id, kind="capability", reason="No access to the production registry")
    tick()
    settle()
    pages = ok_sends()
    assert len(pages) == 1
    assert pages[0]["body"].splitlines()[0] == EVAN

    other = make_task("Retry the flaky fetch")
    block(other, kind="transient", reason="rate limited, may clear")
    tick()
    settle()
    assert len(ok_sends()) == 1, "transient blocks must not page"


def test_reblock_after_unblock_is_a_new_gate_entry_and_pages_again(board):
    """Dedup is per gate *entry*: unblock -> re-block is a fresh human wait."""
    task_id = make_task("Ship the report")
    block(task_id, kind="needs_input", reason="Approve the wording?")
    tick()
    settle()
    assert len(ok_sends()) == 1

    conn = _conn()
    try:
        assert kb.unblock_task(conn, task_id)
    finally:
        conn.close()
    block(task_id, kind="needs_input", reason="Approve the wording?")
    tick()
    settle()
    assert len(ok_sends()) == 2


def test_review_requested_pages_only_for_human_reviewer(board):
    """A review waiting on Evan pages; one waiting on an agent reviewer does not."""
    task_id = make_task("Implement the export endpoint")
    raw_event(
        task_id,
        "review_requested",
        {"summary": "Export endpoint ready", "implementer": "code-monkey", "reviewer": "principal-engineer"},
    )
    tick()
    settle()
    assert sends() == []

    raw_event(
        task_id,
        "review_requested",
        {"summary": "Merge approval needed", "implementer": "code-monkey", "reviewer": "evan"},
    )
    tick()
    settle()
    pages = ok_sends()
    assert len(pages) == 1
    assert pages[0]["body"].splitlines()[0] == EVAN
    assert task_id in pages[0]["body"]


def test_failed_send_is_retried_and_delivers_exactly_one_page(board):
    """Review round 1 defect 1: a failed send must NOT swallow the page.

    A send that returns no ``message_id`` leaves the page durable in the queue;
    when the transport recovers, a later tick delivers it — exactly once.
    """
    set_stub_mode("fail")
    task_id = make_task("Rotate the TLS certs on the edge proxy")
    block(task_id, kind="needs_input", reason="Which CN should the new cert carry?")

    tick()
    wait_until(lambda: len(sends()) >= 1, what="first failed send attempt")

    # The page is durable: it outlives the process, so a gateway restart
    # re-delivers rather than losing the gate silently.
    wait_until(lambda: len(pending()) >= 1, timeout=5.0, what="failed page to stay in the durable queue")

    # Transport recovers; the next tick retries what is still queued.
    set_stub_mode("ok")
    tick()
    settle()

    pages = ok_sends()
    assert len(pages) == 1, f"recovered transport must deliver exactly one page, got {len(pages)}"
    assert pages[0]["body"].splitlines()[0] == EVAN
    assert task_id in pages[0]["body"]
    assert any(not s.get("ok") for s in sends()), "expected at least one failed attempt"
    # And no duplicate behind it: the delivered record left the queue for good.
    time.sleep(0.6)  # a few poll cycles at the test's 0.2 s dial
    assert len(ok_sends()) == 1, "a delivered page must never be sent again"


def test_tick_never_blocks_on_delivery(board):
    """Review round 1 defect 2: the tick must not run the send subprocess.

    ``on_kanban_dispatch_tick`` fires on the dispatcher thread, which every
    board's dispatch shares; a cold ``hermes`` CLI start alone costs 5-7 s and
    a send up to the send timeout. Here the stub sleeps 4 s: the tick must
    return promptly and the worker thread must still deliver the page.
    """
    set_stub_mode("sleep 4")
    task_id = make_task("Cordon the flaky node")
    block(task_id, kind="needs_input", reason="Approve draining the workloads first?")

    elapsed = tick()
    assert elapsed < 2.0, (
        f"tick took {elapsed:.2f}s — delivery ran on the dispatcher thread"
    )

    wait_until(lambda: len(ok_sends()) == 1, timeout=30.0, what="background delivery to land")
    settle()
    assert len(sends()) == 1
