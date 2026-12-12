"""Advisory agent-actor lane guard for CLI verbs that mutate the live install.

R3 lane (card t_5f8a6102): a kanban worker or any agent-session shell that runs
``hermes update`` / plugin / skills / config / gateway-migrate verbs is refused
at the CLI with the allowed path named ("file a deploy request; a human or ops
runs it"). Chat and dashboard surfaces run in gateway context and are NOT
gated here — this module is the CLI layer only.

ADVISORY, NOT SECURITY. The classification below reads environment variables;
anyone who can set one can claim any actor. This is neither authentication nor
a hard boundary — it stops the honest-agent-by-accident case (an agent
session mutating the shared install), not a determined one. The env rules are
the R0 checkpoint rules VERBATIM (``hermes_cli/install_rollback/manifest.py::
detect_actor``, PR #286): cron session env -> cron; kanban/agent-session vars
-> agent; else human. Cron is a distinct actor this gate does NOT refuse —
the unattended plugin lane (R2) owns that policy. If R0 lands first, its
``detect_actor`` remains the manifest bookkeeping twin; consolidating the two
copies is a lane-card call, recorded on the card.
"""

from __future__ import annotations

import functools
import os
import sys
from typing import Any, Callable

__all__ = [
    "agent_actor_detected",
    "detect_actor",
    "guarded_install_verb",
    "mutates_config",
    "mutates_gateway_migrate",
    "mutates_plugins",
    "mutates_skills",
    "mutates_update",
    "refuse_if_agent_actor",
]

# Same tuple, same order, same dialect as R0's manifest.py::_AGENT_ENV_VARS.
_AGENT_ENV_VARS = ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID", "HERMES_SESSION_PLATFORM")


def detect_actor(environ: dict[str, str] | None = None) -> tuple[str, str]:
    """Advisory ``(actor, basis)``: ``cron`` / ``agent`` / ``human`` + what matched."""
    env = os.environ if environ is None else environ
    if (env.get("HERMES_SESSION_SOURCE") or "").strip().lower() == "cron" or env.get(
        "HERMES_CRON_JOB_ID"
    ):
        return "cron", "cron session env"
    for var in _AGENT_ENV_VARS:
        if (env.get(var) or "").strip():
            return "agent", f"env:{var}"
    return "human", "no agent/cron session env"


def agent_actor_detected(environ: dict[str, str] | None = None) -> bool:
    """True when the env classifies this process as an AGENT actor (not cron, not human)."""
    return detect_actor(environ)[0] == "agent"


def refusal_for(verb: str, basis: str) -> str:
    """The refusal line: what was refused, why, and the allowed path."""
    return (
        f"{verb}: refused — running under an agent actor ({basis}; advisory gate). "
        "To apply this change to the install: file a deploy request; a human or ops runs it."
    )


def refuse_if_agent_actor(
    verb: str, environ: dict[str, str] | None = None
) -> int | None:
    """Print the refusal to stderr and return exit code 1 under an agent actor; else None."""
    actor, basis = detect_actor(environ)
    if actor != "agent":
        return None
    print(refusal_for(verb, basis), file=sys.stderr)
    return 1


def guarded_install_verb(verb: str, mutates: Callable[[Any], bool] = lambda args: True):
    """Wrap a CLI handler: refuse under an agent actor when *mutates(args* is True.

    Applied at the parser registration sites (``set_defaults(func=...)``) so
    ``main.py`` stays untouched and tests drive the wrapped handler through the
    same ``args.func`` seam production dispatches through (main.py:3328).
    """

    def wrap(handler: Callable[[Any], Any]) -> Callable[[Any], Any]:
        @functools.wraps(handler)
        def guarded(args):
            if mutates(args):
                rc = refuse_if_agent_actor(verb)
                if rc is not None:
                    return rc
            return handler(args)

        return guarded

    return wrap


# ── per-verb mutation predicates (card t_5f8a6102 gated list) ────────────────

# `--check`/`--plan`/`--list-venv-holders` are read-only update shapes.
_UPDATE_READ_ONLY_FLAGS = ("check", "plan", "list_venv_holders")

# Unconditional mutators; `reset`/`repair-official` mutate only with --restore,
# `snapshot` only via import, `tap` only via add.
_SKILLS_MUTATING_ACTIONS = (
    "trust",
    "untrust",
    "install",
    "update",
    "uninstall",
    "opt-out",
    "opt-in",
)


def mutates_update(args) -> bool:
    # `--gateway` is the /update chat surface: a daemon-spawned child whose
    # inherited env says nothing about the actor. Gateway-context surfaces are
    # out of this gate's scope by ruling; R2/R4 own that policy.
    if getattr(args, "gateway", False):
        return False
    return not any(getattr(args, flag, False) for flag in _UPDATE_READ_ONLY_FLAGS)


def mutates_plugins(args) -> bool:
    # argparse does not canonicalize subparser aliases: `rm`/`uninstall` arrive verbatim.
    _actions = ("install", "update", "remove", "rm", "uninstall")
    return getattr(args, "plugins_action", None) in _actions


def mutates_skills(args) -> bool:
    action = getattr(args, "skills_action", None)
    if action in _SKILLS_MUTATING_ACTIONS:
        return True
    if action in ("reset", "repair-official"):
        return bool(getattr(args, "restore", False))
    if action == "snapshot":
        return getattr(args, "snapshot_action", None) == "import"
    if action == "tap":
        return getattr(args, "tap_action", None) == "add"
    return False


def mutates_config(args) -> bool:
    return getattr(args, "config_command", None) in ("set", "unset")


def mutates_gateway_migrate(args) -> bool:
    if getattr(args, "gateway_command", None) != "migrate":
        return False
    if getattr(args, "dry_run", False) or getattr(args, "status", False):
        return False
    # With --backends: --apply/--restore mutate, a bare report does not.
    # Without --backends: the multiplex convergence itself mutates.
    return (
        not getattr(args, "backends", False)
        or bool(getattr(args, "apply", False))
        or bool(getattr(args, "restore", False))
    )
