"""Turn-result exit policy shared by CLI views and authority-owned workers.

Worker identity is supplied by the caller, not inferred from a daemon's environment.
"""

# Provider walls do not spend a Kanban task's retry budget.
TRANSIENT_PROVIDER_REASONS = frozenset({
    "rate_limit", "upstream_rate_limit", "billing", "overloaded", "server_error", "timeout",
})
# These failures need an operator change; the dispatcher parks the task immediately.
TERMINAL_PROVIDER_REASONS = frozenset({
    "auth", "auth_permanent", "model_not_found", "ssl_cert_verification", "upstream_blocked",
})


def turn_exit_code(
    result, *, kanban_worker: bool, credentials_rate_limited: bool = False,
    credentials_terminal: bool = False, owner_wire_loss: bool = False,
    transient_reasons=TRANSIENT_PROVIDER_REASONS, terminal_reasons=TERMINAL_PROVIDER_REASONS,
) -> int:
    """Preserve completion, interruption and retryable/terminal provider outcomes.

    A Kanban worker whose turn ended with the session's context exhausted exits
    ``KANBAN_COMPRESSION_EXHAUSTED_EXIT_CODE``, which the dispatcher books as a park with a
    hand-off comment rather than a crash (t_f93d5df2).
    """
    if not isinstance(result, dict):
        if owner_wire_loss and kanban_worker:
            # Only this leg can see it, and that is the point: the flag comes from an exception
            # raised before any turn result existed, and a turn that produced a result proved its
            # owner wire still worked.
            from hermes_cli.kanban_db import KANBAN_OWNER_WIRE_LOSS_EXIT_CODE
            return KANBAN_OWNER_WIRE_LOSS_EXIT_CODE
        if credentials_rate_limited and kanban_worker:
            from hermes_cli.kanban_db import KANBAN_RATE_LIMIT_EXIT_CODE
            return KANBAN_RATE_LIMIT_EXIT_CODE
        if credentials_terminal and kanban_worker:
            from hermes_cli.kanban_db import KANBAN_TERMINAL_PROVIDER_EXIT_CODE
            return KANBAN_TERMINAL_PROVIDER_EXIT_CODE
        return 1
    if result.get("interrupted"):
        return 130
    if not (result.get("failed") or result.get("partial") or result.get("completed") is False):
        return 0
    if kanban_worker:
        reason = result.get("failure_reason")
        if reason in transient_reasons:
            from hermes_cli.kanban_db import KANBAN_RATE_LIMIT_EXIT_CODE
            return KANBAN_RATE_LIMIT_EXIT_CODE
        if reason in terminal_reasons:
            from hermes_cli.kanban_db import KANBAN_TERMINAL_PROVIDER_EXIT_CODE
            return KANBAN_TERMINAL_PROVIDER_EXIT_CODE
        if result.get("compression_exhausted"):
            # The session reached its context cap with nothing left to compress (the #98722 typed
            # bit, set by ``agent.turn_overflow``/``turn_truncation``). A retry replays the same
            # transcript into the same wall, so the dispatcher parks the card with a hand-off
            # instead of spending an attempt (t_f93d5df2). Ordered AFTER the provider walls on
            # purpose: a throttled or misconfigured turn is still worth re-running, and this leg
            # only ever replaces an exit 1 that retried and lost the context anyway.
            from hermes_cli.worker_exit_codes import KANBAN_COMPRESSION_EXHAUSTED_EXIT_CODE
            return KANBAN_COMPRESSION_EXHAUSTED_EXIT_CODE
    return 1


def is_owner_wire_loss(exc) -> bool:
    """True when *exc*, or a cause of it, is one of the owner-wire raise sites.

    Delegated to ``hermes_cli.owner_wire_loss`` so every reader shares one exception identity;
    imported here rather than at module scope because this module is imported by CLI views that
    must not pay for the worker/persistence side. The rules that matter live with the marker:
    membership is the ``OwnerWireLoss`` class, decided where the error is raised, and no message is
    ever read — the owner's generic ``managed_worker_failed`` frame reason covered 5 ordinary card
    bugs among the 43 census deaths, and ``GatewayClientError('owner_unavailable')`` is what
    ``hermes_cli.cron`` raises when it cannot reach a session owner at all."""
    from hermes_cli.owner_wire_loss import is_owner_wire_loss as _marker_match
    return _marker_match(exc)


def worker_failure_flags(exc) -> dict:
    """``turn_exit_code`` kwargs for an exception raised before any turn result exists.

    The owner-wire check runs first on purpose: an owner that stopped answering is not this
    profile's credential wall, and the two must not be confused — booking a host stall as the
    quota wall would hide it behind a cooldown, and booking it as a terminal provider error would
    park the card for an operator who has nothing to fix."""
    if is_owner_wire_loss(exc):
        return {"owner_wire_loss": True}
    return credential_failure_flags(exc)


def credential_failure_flags(exc) -> dict:
    """``turn_exit_code`` credential kwargs for an exception raised before any turn result exists.

    Same predicates as the one-shot CLI's ``_ensure_runtime_credentials``: a quota/rate-limit
    ``AuthError`` is transient, only an explicit re-authentication requirement is terminal. The
    cause chain is walked because agent construction wraps the resolver's error."""
    from hermes_cli.auth import AuthError, is_rate_limited_auth_error
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, AuthError):
            return {"credentials_rate_limited": is_rate_limited_auth_error(exc),
                    "credentials_terminal": bool(exc.relogin_required)}
        exc = exc.__cause__ or exc.__context__
    return {}
