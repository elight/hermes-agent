"""kanban-gate-pager — every gate event that waits on Evan reaches Matrix.

Kanban card ``t_89330a9a``. The approval-mention audit
(``analyses/matrix-approval-mention-audit-2026-11-28``) found 173 of 185 gate
events never reached Matrix: the gateway notifier is subscription-gated and
silent by design on ``needs_input`` blocks and ``gave_up``. This plugin pages
Evan directly — line 1 is the bare ``@evan`` MXID so the real ``m.mentions``
field fires the phone — once per card per gate entry.

The plugin subscribes to ``on_kanban_dispatch_tick`` (fires in the dispatcher
process, once per board, strictly after the dispatch lock is released) and
scans ``task_events`` past a persisted watermark. These tests drive the real
hook through ``invoke_hook`` with the same kwargs ``dispatch_once`` passes, and
capture the Matrix send by pointing ``hermes_bin`` at a stub executable that
records argv + the message body. No network, no real CLI.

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
from typing import Iterator, Optional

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
    ever touching Matrix.
    """
    home = Path(os.environ["HERMES_HOME"])
    capture = home / "sends.jsonl"

    stub_py = home / "hermes_stub.py"
    # The capture path is baked into the stub rather than passed through the
    # environment: the plugin spawns the stub with a plain environment, exactly
    # as production spawns `hermes`, so the stub must be self-contained.
    stub_py.write_text(
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "body = ''\n"
        "if '--file' in args:\n"
        "    with open(args[args.index('--file') + 1], encoding='utf-8') as f:\n"
        "        body = f.read()\n"
        f"with open({str(capture)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'argv': args, 'body': body}) + '\\n')\n"
        "print(json.dumps({'message_id': '$stub_event', 'mirrored': True}))\n",
        encoding="utf-8",
    )
    stub = home / "hermes-stub"
    stub.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{stub_py}" "$@"\n', encoding="utf-8"
    )
    stub.chmod(0o755)
    os.environ["GATE_PAGER_CAPTURE"] = str(capture)  # the tests' own handle on it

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
        f'    room: "{ROOM}"\n',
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

def tick(board: str = BOARD) -> None:
    """Fire the real hook with the kwargs ``dispatch_once`` passes after the lock."""
    invoke_hook(
        "on_kanban_dispatch_tick",
        board=board,
        profile_name="test",
        dry_run=False,
        outcome="ok",
        result=None,
    )


def sends() -> list[dict]:
    capture = Path(os.environ["GATE_PAGER_CAPTURE"])
    if not capture.exists():
        return []
    return [json.loads(line) for line in capture.read_text(encoding="utf-8").splitlines() if line.strip()]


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

    pages = sends()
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

    pages = sends()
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
    assert len(sends()) == 1

    for _ in range(3):
        raw_event(task_id, "respawn_guarded", {"reason": "infrastructure_cooldown"})
        tick()
    assert len(sends()) == 1, "a parked card must not re-page on later ticks"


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

    assert sends() == [], "dependency waits must never page"


def test_transient_and_capability_blocks(board):
    """``capability`` is a human gate and pages; ``transient`` is not and does not."""
    task_id = make_task("Deploy the fleet plugin")
    block(task_id, kind="capability", reason="No access to the production registry")
    tick()
    pages = sends()
    assert len(pages) == 1
    assert pages[0]["body"].splitlines()[0] == EVAN

    other = make_task("Retry the flaky fetch")
    block(other, kind="transient", reason="rate limited, may clear")
    tick()
    assert len(sends()) == 1, "transient blocks must not page"


def test_reblock_after_unblock_is_a_new_gate_entry_and_pages_again(board):
    """Dedup is per gate *entry*: unblock -> re-block is a fresh human wait."""
    task_id = make_task("Ship the report")
    block(task_id, kind="needs_input", reason="Approve the wording?")
    tick()
    assert len(sends()) == 1

    conn = _conn()
    try:
        assert kb.unblock_task(conn, task_id)
    finally:
        conn.close()
    block(task_id, kind="needs_input", reason="Approve the wording?")
    tick()
    assert len(sends()) == 2


def test_review_requested_pages_only_for_human_reviewer(board):
    """A review waiting on Evan pages; one waiting on an agent reviewer does not."""
    task_id = make_task("Implement the export endpoint")
    raw_event(
        task_id,
        "review_requested",
        {"summary": "Export endpoint ready", "implementer": "code-monkey", "reviewer": "principal-engineer"},
    )
    tick()
    assert sends() == []

    raw_event(
        task_id,
        "review_requested",
        {"summary": "Merge approval needed", "implementer": "code-monkey", "reviewer": "evan"},
    )
    tick()
    pages = sends()
    assert len(pages) == 1
    assert pages[0]["body"].splitlines()[0] == EVAN
    assert task_id in pages[0]["body"]
