"""The failure vocabulary of ``hermes_cli.install_rollback``.

Every refusal this library makes is one of these, so the CLI and future lane
adapters catch the base class and nothing else. Refusals are never silent:
each carries the operator-facing reason (and for the downgrade refusal, the
guard's named recovery point) in ``str(exc)``.
"""

from __future__ import annotations


class InstallRollbackError(RuntimeError):
    """Base: a checkpoint could not be taken, completed, or restored."""


class DeniedPathError(InstallRollbackError):
    """A checkpoint named a path the rollback core may never copy or restore.

    Session/state/kanban databases and their sidecars are data, not install
    state; anything outside the Hermes home is out of the R0 contract. Both
    :func:`~hermes_cli.install_rollback.api.begin_change` and
    :func:`~hermes_cli.install_rollback.restore.restore` fail closed on this.
    """


class SchemaMigrationUndeclaredError(InstallRollbackError):
    """The change declares a schema migration with no down-step and no snapshot.

    Rolling code back under a migrated database silently corrupts the newer
    store, so the parent ruling refuses such a change at checkpoint time
    rather than at restore time.
    """


class UnknownChangeError(InstallRollbackError):
    """The change-id names no readable checkpoint in this home."""


class RestoreRefusedError(InstallRollbackError):
    """The restore was refused before anything moved (e.g. the downgrade guard).

    ``str(exc)`` is the refusal text to show the operator verbatim.
    """


class RestoreFailedError(InstallRollbackError):
    """A restore ran but one or more parts could not be applied.

    ``steps`` carries the per-part outcome list so the operator can see which
    half of the checkpoint landed.
    """

    def __init__(self, message: str, steps: list[dict]) -> None:
        super().__init__(message)
        self.steps = steps
