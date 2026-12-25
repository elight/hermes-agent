"""The one marker a Kanban worker's death needs: "I lost the wire to my owner."

Leaf module on purpose (t_fce58510): it imports nothing, so the worker's persistence layer
(``agent.runtime_session_store``), the worker CLI (``hermes_cli.kanban_worker_client``), the
worker entrypoint (``agent.managed_worker``) and the exit-code computation
(``hermes_cli.turn_exit``) can all agree on the same exception identity without dragging each
other's dependencies in. Exception identity is the whole point — the classification must not rest
on the words in a crash text, because a dead process's crash text is the worker's own output, and
t_de9e74d4 round 2 measured that the diagnostic strings appear only where a card bug could quote
them (0 of 43 real deaths carried them in the one clause the dispatcher actually controls).

The concrete deaths each derive from ``OwnerWireLoss`` at the site that raises them, and each ALSO
derives from the base its existing handlers already catch, so widening the taxonomy cannot silently
escape a ``except`` that was written for the older class:

- ``OwnerReceiptTimeout`` (TimeoutError) — the owner stopped answering the receipt wait.
- ``OwnerUnavailable`` (WorkerPersistenceError) — no owner is discoverable to ask.
- ``OwnerAdmissionUnknown`` (GatewayClientError) — the owner accepted the admission and the answer
  never arrived, so the outcome is unknown by construction.

Nothing here means "the work failed". A card must not be charged for any of them: the dispatcher
books them as infrastructure (requeue, no failure counted, never parked) and the respawn guard
spaces the retry.
"""

from __future__ import annotations


class OwnerWireLoss(Exception):
    """Sealed marker: this worker lost its only route to the owner that holds its result.

    Derive from this AND the base your ``except`` already handles. Never raise it bare, and never
    widen it to cover a failure the card could have caused — that would exempt real bugs from the
    circuit breaker, which is the opposite of what this taxonomy is for."""


OWNER_WIRE_LOSS_REASON = 'owner_wire_loss'
# The closed set of death reasons that mean "the owner wire is gone", shared by every reader: the
# worker names it (``agent.managed_worker.death_frame``), the owner accepts it on an ``error`` frame
# (``gateway.session_managed_worker.worker_error_reason``) and records it on the run's ``worker_lost``
# event, and the dispatcher books it as infrastructure (``hermes_cli.kanban_owner_recovery``).
# A set, not one constant, so a second named wire-loss death can be added in one place — but nothing
# may ever be added here to absorb a card-caused failure.
OWNER_WIRE_LOSS_REASONS = frozenset({OWNER_WIRE_LOSS_REASON})


def is_owner_wire_loss(exc: BaseException) -> bool:
    """True when ``exc`` IS the owner-wire-loss marker or was raised directly because of it.

    The walk is by type, never by message: t_de9e74d4 round 2 found every family string this could
    have matched sitting in the worker's own tail (reproducible by any card bug), and
    ``GatewayClientError("owner_unavailable")`` is already in use by ``hermes_cli.cron`` for an
    unrelated condition — a name match would have mislabelled those as host faults.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OwnerWireLoss):
            return True
        # A raise site names ONE cause; a bare re-raise may add an unrelated context. Following the
        # explicit chain first keeps a wrapped wire-loss visible without trusting incidental frames.
        current = current.__cause__ or current.__context__
    return False
