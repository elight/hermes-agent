"""Config-declared hook registration, importable without the gateway monolith (t_3adfb2f2).

``GatewayStartupMixin._register_config_hooks`` was the only way to register the ``hooks:``
block of a profile's config — and reaching it imported ``gateway.run_startup`` (the gateway
startup monolith: ~2.5 CPU-s of imports warm). The restart-safe cron worker registers the
same hooks on every fire (#131764) and must not pay that import, so the body lives here and
the mixin delegates. Semantics are unchanged, including non-interactivity: the caller
process never prompts, so consent resolves from the allowlist / ``--accept-hooks`` /
``HERMES_ACCEPT_HOOKS`` / ``hooks_auto_accept``, and the function never raises.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("agent.config_hooks")


def register_config_hooks(fail_fmt: str, *fail_args, level: int = logging.DEBUG,
                          log_to: logging.Logger | None = None) -> None:
    """Register declarative shell hooks + outbound webhooks from the CURRENT scope's config.

    The caller never prompts (register_from_config defaults to ``interactive=False``), even
    when a hidden console makes stdin look like a TTY, so consent must come from the allowlist,
    --accept-hooks, HERMES_ACCEPT_HOOKS, or hooks_auto_accept: true; ``accept_hooks=False`` lets
    register_from_config resolve env + config.
    Never raises (logged at ``level``, on ``log_to`` when the caller wants its own logger).
    """
    try:
        from hermes_cli.config import load_config
        from agent.shell_hooks import register_from_config
        from agent.outbound_webhooks import register_from_config as register_outbound_webhooks
        _hooks_cfg = load_config()
        register_from_config(_hooks_cfg, accept_hooks=False)
        register_outbound_webhooks(_hooks_cfg)
    except Exception:  # health: allow BLE001 -- never-raises config boundary extracted verbatim from gateway.run_startup: the traceback IS logged below via exc_info=True
        (log_to or logger).log(level, fail_fmt, *fail_args, exc_info=True)
