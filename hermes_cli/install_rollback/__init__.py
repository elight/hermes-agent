"""Install-state checkpoints and restore — the R0 rollback core (dormant).

Records the previous state of the live install BEFORE a change (checkout
commit/ref, config files, plugin install metadata, plugin trees) and restores
all of it together later. Session and kanban databases are DATA: they are
never checkpointed and never restored.

This is a LIBRARY plus the ``hermes rollback`` verb. No existing path (the
update pipeline, plugin commands, config writers, ops deploy) calls it yet —
the later lane cards adopt :func:`begin_change` / :func:`complete_change` at
their commit points. Not to be confused with the conversation checkpoint
system (``hermes checkpoints`` / chat ``/rollback`` / ``agent/checkpoints/``),
which snapshots working directories per session and owns those names.
"""

from __future__ import annotations

from hermes_cli.install_rollback.api import (
    begin_change,
    complete_change,
    list_checkpoints,
    prune_store,
    store_dir,
)
from hermes_cli.install_rollback.cli import register_cli
from hermes_cli.install_rollback.errors import (
    DeniedPathError,
    InstallRollbackError,
    RestoreFailedError,
    RestoreRefusedError,
    SchemaMigrationUndeclaredError,
    UnknownChangeError,
)
from hermes_cli.install_rollback.restore import restore

__all__ = [
    "DeniedPathError",
    "InstallRollbackError",
    "RestoreFailedError",
    "RestoreRefusedError",
    "SchemaMigrationUndeclaredError",
    "UnknownChangeError",
    "begin_change",
    "complete_change",
    "list_checkpoints",
    "prune_store",
    "register_cli",
    "restore",
    "store_dir",
]
