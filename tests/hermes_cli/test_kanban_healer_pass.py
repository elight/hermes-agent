"""Tests for the healer's tick entry point and its schema ownership.

Card t_4765f873 (CI fix round, principal-engineer strategy call items 4+5):

* ``run_healer_pass`` is the ONLY thing the dispatcher tick calls: the
  try/except that keeps a healer failure from taking the tick down lives in
  the healer, not in ``kanban_db_dispatch.py``.
* ``ensure_healer_schema`` is the sole source of the healer tables:
  ``kanban_db.py``'s ``SCHEMA_SQL`` no longer mentions them. Board init
  (kanban_db_connect) calls the ensure — the approved head's create-at-
  connect timing — so every reader sees the schema before any pass; a real
  pass only repairs a legacy table missing the watermark column, and dry
  runs write nothing at all (DDL is a write). DDL only, never a row.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_healer as heal
from hermes_cli.kanban_worker_error import is_drain_window_error

# Verbatim from the live census, as in test_kanban_healer.py. Its
# owner-refusal tail makes it drain-class (t_f686a76e): the post-fix
# breaker books it as infrastructure, so crash_park recreates the
# pre-fix park shape around it.
ERR_WORKER_LOST = (
    "pid 3743635 exited with code 1 [managed worker lost: managed_worker_failed] "
    "Worker's last output: 'Session: local-d596ecd3 Kanban owner refused: Kanban "
    "execution unknown; retained by owner Session: local-8b1d6728'"
)
# Real-crash stand-in used by crash_park to recreate a PRE-fix park on text
# the post-t_f686a76e breaker books as infrastructure and never parks on.
_LEGACY_TRIP_TEXT = (
    "pid 1 exited with code 1 [legacy park stand-in] — breaker trip driven "
    "to recreate the pre-fix kernel's park shape"
)

_BOARD = "test-board"


@pytest.fixture
def healer_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def conn(healer_home: Path):
    connection = kbc.connect()
    try:
        yield connection
    finally:
        connection.close()


def _tables(connection) -> set[str]:
    return {r[0] for r in connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


def crash_park(connection, task_id: str, error: str) -> None:
    """Park like the real failure breaker (same procedure as
    test_kanban_healer.py: drive the counter to the breaker limit).

    Drain-window text (t_f686a76e) is booked as infrastructure: the
    post-fix breaker never parks on it. ERR_WORKER_LOST carries the
    owner-refusal tail that the classifier now reads as an admission-
    window death, so recreate the PRE-fix park shape: trip on a
    real-crash stand-in, then stamp the recorded census text where the
    pre-fix kernel wrote it (the healer reads last_failure_error)."""
    tripped = _drive_breaker(connection, task_id, error)
    if not tripped and is_drain_window_error(error):
        tripped = _drive_breaker(connection, task_id, _LEGACY_TRIP_TEXT)
        assert tripped, "legacy park simulation did not trip"
        connection.execute("UPDATE tasks SET last_failure_error = ? WHERE id = ?",
                           (error[:500], task_id))
        connection.execute(
            "UPDATE task_events SET payload = json_set(payload, '$.error', ?)"
            " WHERE id = (SELECT id FROM task_events WHERE task_id = ?"
            " AND kind = 'gave_up' ORDER BY id DESC LIMIT 1)",
            (error[:500], task_id))
        connection.commit()
        return
    assert tripped, "breaker did not trip"


def _drive_breaker(connection, task_id: str, error: str) -> bool:
    tripped = False
    for _ in range(3):
        tripped = kbd._record_task_failure(connection, task_id, error,
                                           outcome="crashed")
        if tripped:
            break
    return tripped


def new_task(connection, title: str = "card") -> str:
    return kb.create_task(connection, title=title, assignee="code-monkey",
                          created_by="principal-engineer")


# ---------------------------------------------------------------------------
# Item 5: the healer owns its schema (kanban_db.py returned to main's bytes)
# ---------------------------------------------------------------------------

def test_schema_sql_does_not_own_healer_tables_but_init_creates_them(conn) -> None:
    """Ownership proof (strategy item 5): kanban_db.py's SCHEMA_SQL never
    mentions healer_* (that file sits at its FILE_LINES ratchet — the healer
    schema is the healer's business), yet a freshly initialized board has
    both tables: board init goes through ensure_healer_schema, so readers
    (dashboard, tests, the next tick) see the schema before any pass runs."""
    assert "healer_task_state" not in kb.SCHEMA_SQL
    assert "healer_groups" not in kb.SCHEMA_SQL
    assert {"healer_task_state", "healer_groups"} <= _tables(conn)


def test_ensure_healer_schema_is_idempotent(conn) -> None:
    heal.ensure_healer_schema(conn)
    heal.ensure_healer_schema(conn)
    assert {"healer_task_state", "healer_groups"} <= _tables(conn)
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(healer_task_state)")}
    assert "last_event_id" in cols


def test_ensure_healer_schema_upgrades_legacy_table(conn) -> None:
    """Boards where a pre-release probe created the table without the
    watermark column get ALTERed, not skipped."""
    conn.execute("DROP TABLE healer_task_state")
    conn.execute(
        "CREATE TABLE healer_task_state ("
        " task_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,"
        " phase TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,"
        " delay_s REAL NOT NULL DEFAULT 0, next_retry_at REAL,"
        " last_action_at REAL NOT NULL, updated_at REAL NOT NULL)"
    )
    heal.ensure_healer_schema(conn)
    cols = {r[1] for r in conn.execute(
        "PRAGMA table_info(healer_task_state)")}
    assert "last_event_id" in cols


def test_dry_run_pass_leaves_tables_readable_and_empty(conn) -> None:
    """A dry pass reports intent and writes no ROWS — but after it the
    healer tables exist and read as empty, so a dashboard/test can query
    them on a board that has only ever seen dry runs."""
    heal.heal_board(conn, board=_BOARD, dry_run=True, now=1_700_000_000)
    assert conn.execute("SELECT COUNT(*) FROM healer_task_state").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM healer_groups").fetchone()[0] == 0


def test_disabled_pass_leaves_tables_readable_and_empty(conn, monkeypatch) -> None:
    """A disabled tick must not explode on, or hide, the healer tables."""
    monkeypatch.setattr(heal, "healer_config",
                        lambda: heal.HealerConfig(enabled=False))
    heal.heal_board(conn, board=_BOARD, now=1_700_000_000)
    assert conn.execute("SELECT COUNT(*) FROM healer_task_state").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Item 4: run_healer_pass — the dispatcher's whole healer surface
# ---------------------------------------------------------------------------

def test_run_healer_pass_reports_engaged_cards(conn) -> None:
    t = new_task(conn, title="pass heals")
    crash_park(conn, t, ERR_WORKER_LOST)
    result = kbd.DispatchResult()
    heal.run_healer_pass(conn, board=_BOARD, dry_run=False, result=result)
    assert result.healed == [t]


def test_run_healer_pass_swallows_and_logs_the_traceback(conn, monkeypatch) -> None:
    """The healer must never take the dispatch tick down: any failure is
    logged with traceback and the tick continues with an empty ``healed``."""
    def _boom(*_a, **_k):
        raise RuntimeError("healer exploded")

    logged: list[tuple] = []
    monkeypatch.setattr(heal, "heal_board", _boom)
    monkeypatch.setattr(heal._kb._log, "exception",
                        lambda *a, **k: logged.append(a))
    result = kbd.DispatchResult()
    heal.run_healer_pass(conn, board=_BOARD, dry_run=False, result=result)
    assert result.healed == []
    assert logged, "the swallowed failure must be logged with traceback"
