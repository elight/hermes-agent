"""The ``<root>/kanban/current`` board-pointer trio (one-line active-board slug).

Moved verbatim out of ``hermes_cli/kanban_db/__init__.py`` per the health
ratchet's FILE_LINES remedy (the facade is over its cap and may only shrink;
moved code keeps its caps). ``hermes_cli.kanban_db`` re-exports all three, so
``kb.current_board_path`` / ``kb.set_current_board`` / ``kb.clear_current_board``
stay the canonical attribute paths for callers, patched tests, and late-bound
``_kb`` references.
"""
from __future__ import annotations

import contextlib
from pathlib import Path


def current_board_path() -> Path:
    """``<root>/kanban/current`` — one-line slug written by ``boards switch``; absent = ``default``."""
    from hermes_cli import kanban_db as _kb  # late-bound: origin-resident private

    return _kb.kanban_home() / "kanban" / "current"


def set_current_board(slug: str) -> Path:
    """Persist ``slug`` as the active board; returns the file written. Does NOT
    check the board exists — callers do (so ``boards switch <typo>`` errors)."""
    from hermes_cli import kanban_db as _kb  # late-bound: origin-resident private

    _kb._assert_not_delegated_child_mutation()
    normed = _kb._require_slug(slug)
    path = current_board_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(normed + "\n", encoding="utf-8")
    return path


def clear_current_board() -> None:
    """Remove ``<root>/kanban/current`` so the active board reverts to ``default``."""
    from hermes_cli import kanban_db as _kb  # late-bound: origin-resident private

    _kb._assert_not_delegated_child_mutation()
    with contextlib.suppress(FileNotFoundError):
        current_board_path().unlink()
