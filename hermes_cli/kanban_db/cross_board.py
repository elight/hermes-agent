"""Sanctioned cross-board comment scope (ruling t_5e200bf8, Evan via vory, 2026-11-29).

Moved verbatim out of ``hermes_cli/kanban_db/__init__.py`` per the health
ratchet's FILE_LINES remedy (that facade is over its line cap and may only
shrink; moved code keeps its caps). ``hermes_cli.kanban_db`` re-exports every
name, so ``kb.sanctioned_cross_board_comment`` / ``_kb.in_sanctioned_...`` /
``kb.board_db_path_unpinned`` keep resolving from the facade.

A fenced execution (dispatcher worker / delegated child or descendant) may
write EXACTLY ONE thing onto a sibling board: a comment through the audited
add_comment path, invoked as `hermes kanban --board <slug> comment ...`.
Enforcement lives in the CLI gate (hermes_cli.kanban._cross_board_ruling),
because the env pins are advisory scoping — `env -u` strips them (proven by
qa run 2832). This contextvar is the scope that context opens: it lets the
explicit --board target resolve to the board it NAMES (instead of being
re-pinned onto the worker's own board) and lets the single comment write
pass the DB-layer child fence. The gate opens it ONLY for the comment verb;
nothing else may run inside it.
"""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
from pathlib import Path

_SANCTIONED_CROSS_BOARD_COMMENT: ContextVar[bool] = ContextVar(
    "hermes_kanban_sanctioned_cross_board_comment", default=False,
)


@contextlib.contextmanager
def sanctioned_cross_board_comment():
    """Open the ruling's single sanctioned cross-board write for this context.

    Entry is owned exclusively by the CLI cross-board ruling gate, which
    reaches it only for ``hermes kanban --board <other> comment <task> ...``
    from a fenced execution. Within it the write must stay a single audited
    comment row (+ its ``commented`` event): no lifecycle side effects."""
    token = _SANCTIONED_CROSS_BOARD_COMMENT.set(True)
    try:
        yield
    finally:
        _SANCTIONED_CROSS_BOARD_COMMENT.reset(token)


def in_sanctioned_cross_board_comment() -> bool:
    """True while the sanctioned cross-board comment scope is open."""
    return _SANCTIONED_CROSS_BOARD_COMMENT.get()


def board_db_path_unpinned(board: str | None = None) -> Path:
    """Resolved DB path for *board* ignoring every ``HERMES_KANBAN_*`` pin —
    used by the cross-board ruling gate to compare a named target against the
    execution's own board. Not for routing real writes."""
    from hermes_cli import kanban_db as _kb  # late-bound: origin-resident private

    return _kb._board_path(None, board, ("kanban.db",), "kanban.db").resolve()
