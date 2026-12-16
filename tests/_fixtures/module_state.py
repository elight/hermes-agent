"""Restore module bindings after tests that call ``importlib.reload``.

``reload()`` rebuilds a module's ``__dict__`` in place. Every class or
function that earlier code imported (including pytest's collection-time
imports) then differs by identity from what the module attribute holds, so a
later test's ``is`` assertions and ``pytest.raises`` matching see split
identities — and module-level path anchors recomputed from a temporary
``HERMES_HOME`` (``cron.jobs.JOBS_FILE``) stay pointing at the finished
test's temp dir. Several cron tests reload on purpose to pick up a temp
home; none of them restored the original bindings. Snapshot before the
reload and restore on teardown keeps one identity per import name for the
whole process.
"""

from __future__ import annotations

import contextlib
import sys
from typing import Iterator


def snapshot_for_restore(*modules):
    """Return a callable reverting each module's ``__dict__`` to right now.

    Call BEFORE the test's ``reload()``; pass the result to teardown
    (``request.addfinalizer``) to undo every binding the reload made.
    """
    snapshots = [(module, dict(module.__dict__)) for module in modules]

    def restore() -> None:
        for module, snapshot in snapshots:
            if sys.modules.get(module.__name__) is not module:
                continue  # replaced in sys.modules outright; not ours to fix
            module.__dict__.clear()
            module.__dict__.update(snapshot)

    return restore


@contextlib.contextmanager
def restored_modules(*modules) -> Iterator[None]:
    """Context-manager form for reloads inside a test body."""
    restore = snapshot_for_restore(*modules)
    try:
        yield
    finally:
        restore()
