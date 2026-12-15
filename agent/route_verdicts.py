"""What a route taught this session about itself, and the reset when the session changes route.

A route verdict is set after one endpoint/model rejected something: a reasoning disable, a
reasoning effort, the ``stream_options`` usage extension, a stream (``_disable_streaming``), or its
own Codex encrypted-reasoning replay (``_codex_reasoning_replay_enabled`` and
``_codex_reasoning_replay_rejected``, #61552). It is a fact about that route, not about the
session. These start the new route without the old route's verdicts: a ``/model`` switch, a
fallback activation, a credential rotation that moves the endpoint, a credential refresh that
returns another base URL, transport recovery back to the primary's URL, and a primary restore.
The primary's own verdicts come back with it. ``_disable_streaming`` resets to the configured
``model.streaming`` seed, not ``False``.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from collections import OrderedDict
from typing import Any

logger = logging.getLogger(__name__)

ROUTE_REJECTION_FIELDS = (
    "_reasoning_disable_rejected", "_reasoning_floor_required", "_reasoning_effort_rejected",
    "_stream_options_unsupported",
)
# Everything ``reset_route_verdicts`` touches, for code that saves and restores a route's verdicts.
ROUTE_VERDICT_FIELDS = (
    *ROUTE_REJECTION_FIELDS, "_disable_streaming", "_codex_reasoning_replay_enabled", "_codex_reasoning_replay_rejected",
)


def reset_route_verdicts(agent: Any) -> None:
    """Clear every per-route rejection verdict on ``agent`` (called whenever the route changes)."""
    agent._route_visit = route_visit(agent) + 1  # re-arms the one-shot repairs (TurnRetryState)
    for name in ROUTE_REJECTION_FIELDS:
        setattr(agent, name, False)
    if hasattr(agent, "_disable_streaming"):  # back to the configured ``model.streaming`` seed (agent_init)
        agent._disable_streaming = bool(getattr(agent, "_disable_streaming_seed", False))
    from agent.turn_recovery_codex import reset_codex_reasoning_replay
    reset_codex_reasoning_replay(agent)


def reset_route_verdicts_if_moved(agent: Any, prior_base_url: Any) -> None:
    """``reset_route_verdicts`` when ``agent.base_url`` now names another endpoint than
    ``prior_base_url``: for code that assigns a refreshed ``base_url`` directly. A refresh that
    keeps the endpoint keeps its verdicts."""
    from hermes_cli.route_identity import normalize_route_base_url
    if normalize_route_base_url(prior_base_url or "") != route_endpoint(agent):
        reset_route_verdicts(agent)


# The primary's verdicts ride in its ``_primary_runtime`` snapshot, so a ``/model`` switch (which
# rebuilds that snapshot) can never hand one primary's verdicts to the next. They are stamped with
# the endpoint that earned them: a pool rotation can move the primary to another base URL.
PRIMARY_VERDICTS_KEY = "route_verdicts"


def snapshot_route_verdicts(agent: Any) -> dict[str, Any]:
    """The current route's verdict values, for ``apply_route_verdicts`` to put back."""
    return {name: getattr(agent, name) for name in ROUTE_VERDICT_FIELDS if hasattr(agent, name)}


def apply_route_verdicts(agent: Any, values: dict[str, Any]) -> None:
    for name, value in values.items():
        setattr(agent, name, value)


def route_endpoint(agent: Any) -> str:
    """``agent.base_url`` normalized: the key a route verdict and a one-shot repair are bound to."""
    from hermes_cli.route_identity import normalize_route_base_url
    return normalize_route_base_url(getattr(agent, "base_url", "") or "")


def route_visit(agent: Any) -> int:
    """Counts ``reset_route_verdicts`` calls: a one-shot repair is spent for one route visit."""
    visit = getattr(agent, "_route_visit", 0)
    return visit if isinstance(visit, int) else 0  # test doubles with a catch-all __getattr__


def _stamp_primary_verdicts(agent: Any, rt: Any) -> Any:
    """Record the live verdicts in ``rt`` when the agent is on its primary right now."""
    if isinstance(rt, dict) and not getattr(agent, "_fallback_activated", False):
        rt[PRIMARY_VERDICTS_KEY] = {"base_url": route_endpoint(agent), "values": snapshot_route_verdicts(agent)}
    return rt


def save_primary_route_verdicts(agent: Any) -> None:
    """Keep the primary route's verdicts while a fallback runs, so restoring the primary does not
    re-learn each one with a failed request. Only the hop that leaves the primary saves."""
    _stamp_primary_verdicts(agent, getattr(agent, "_primary_runtime", None))


def restore_primary_route_verdicts(agent: Any, rt: dict[str, Any]) -> None:
    """Put back what ``save_primary_route_verdicts`` kept in ``rt``, once the primary (and its
    credential pool entry) is reinstalled, and only on the endpoint that earned them."""
    saved = rt.get(PRIMARY_VERDICTS_KEY)
    if saved and saved.get("base_url") == route_endpoint(agent):
        apply_route_verdicts(agent, saved.get("values") or {})
    rt.pop(PRIMARY_VERDICTS_KEY, None)


def primary_runtime_for_restore(agent: Any) -> Any:
    """A copy of ``agent._primary_runtime`` for a ``/model ... --once`` restore, carrying the
    primary's current verdicts (the live ones when the agent is on its primary right now)."""
    return _stamp_primary_verdicts(agent, copy.deepcopy(getattr(agent, "_primary_runtime", None)))


# ── process-wide storm cooldown for rejected reasoning efforts ───────────────────────
#
# The verdicts above live on ONE agent; the gateway builds a fresh agent per session and
# per lane (cron firing, delegation resume, wake recovery). Route moves deliberately
# RE-ARM a spent repair — an endpoint's vocabulary can heal mid-process (welcome-tier
# heals) — so an occasional re-learn with one fresh 400 is correct and stays. What is not
# correct: an endpoint whose effort vocabulary flipped permanently (a radiance redeploy
# dropped ``medium`` on 2026-12-12) while a lane respawned an agent per turn: every fresh
# agent re-earned the same 400 with the same request shape, every few seconds, for 14
# minutes (t_2accb7a2: the gateway 400 storm against gozer/flashnext).
#
# This module counts rejections of one (provider, endpoint, model, effort) shape and arms
# a cooldown once they are a storm (``_STORM_THRESHOLD`` inside ``_STORM_WINDOW_S``).
# While a cooldown holds, ``chat_completion_helpers._reasoning_config_for_wire`` sends no
# reasoning config for that shape — the route default, exactly what the rejection rung's
# own retry uses — so the loop cannot re-issue the rejected request. Below the threshold
# nothing changes: re-arm semantics are untouched. Cap bounds memory; the cooldown TTL
# bounds how long a legitimate vocabulary heal stays hidden.

_STORM_WINDOW_S = 30.0
_STORM_THRESHOLD = 3
_STORM_COOLDOWN_S = 600.0
_STORM_KEY_CAP = 64
_effort_rejections: OrderedDict[tuple, list] = OrderedDict()  # key -> recent rejection times
_effort_cooldown_until: dict[tuple, float] = {}
_effort_storm_logged: set = set()
_effort_rejections_lock = threading.Lock()


def _effort_memo_key(agent: Any, effort: Any) -> tuple:
    return (str(getattr(agent, "provider", "") or "").strip().lower(),
            route_endpoint(agent),
            str(getattr(agent, "model", "") or "").strip().lower(),
            str(effort or "").strip().lower())


def note_route_effort_rejected(agent: Any, effort: Any) -> bool:
    """Record that this endpoint refused *effort* for this model right now. Returns True
    when this rejection ARMED the storm cooldown (caller may log it as a storm)."""
    key = _effort_memo_key(agent, effort)
    if not key[1] or not key[3]:
        return False  # no endpoint or no named effort: nothing to key a cooldown on
    now = time.monotonic()
    armed = False
    with _effort_rejections_lock:
        stamps = _effort_rejections.setdefault(key, [])
        stamps[:] = [t for t in stamps if now - t <= _STORM_WINDOW_S]
        stamps.append(now)
        _effort_rejections[key] = stamps
        _effort_rejections.move_to_end(key)
        while len(_effort_rejections) > _STORM_KEY_CAP:
            _effort_rejections.popitem(last=False)
        if len(stamps) >= _STORM_THRESHOLD:
            _effort_cooldown_until[key] = now + _STORM_COOLDOWN_S
            armed = key not in _effort_storm_logged  # True only on the arming rejection
            _effort_storm_logged.add(key)
    if armed:
        logger.warning("Storm guard armed: %s/%s repeatedly refuses reasoning effort %r "
                       "(endpoint %s) — fresh agents will skip that level for %ds instead "
                       "of re-earning the 400 per turn",
                       key[0], key[2], key[3], key[1], int(_STORM_COOLDOWN_S))
    return armed


def route_effort_rejected(agent: Any, effort: Any) -> bool:
    """Whether the cooldown for this shape is holding (a storm was armed and has not aged
    out). Below-threshold rejections never suppress: re-arm stays real."""
    key = _effort_memo_key(agent, effort)
    now = time.monotonic()
    with _effort_rejections_lock:
        until = _effort_cooldown_until.get(key)
        if until is None:
            return False
        if until <= now:
            _effort_cooldown_until.pop(key, None)
            _effort_storm_logged.discard(key)
            _effort_rejections.pop(key, None)
            return False
        return True


def reset_route_effort_memo() -> None:
    """Test seam: drop every recorded rejection and cooldown."""
    with _effort_rejections_lock:
        _effort_rejections.clear()
        _effort_cooldown_until.clear()
        _effort_storm_logged.clear()
        _suppressed_logged.clear()


_suppressed_logged: set = set()


def apply_effort_storm_cooldown(agent: Any, cfg: Any) -> Any:
    """Demote an ENABLED effort whose rejection has become a storm in this process.

    The per-agent verdict (``_reasoning_effort_rejected``) stops one agent; this consults
    the cooldown above, written by the rejection rung, so once one (route, effort) shape
    is refused repeatedly the next FRESH agent (gateway cron firing, delegation resume,
    wake recovery all build one per turn) never re-sends it: the turn runs with no
    reasoning config — the route default — exactly what the rejection rung's own retry
    uses. Below the storm threshold nothing is demoted: route moves re-arm deliberately
    (welcome-tier heals are real). ``cfg`` is the resolved wire reasoning config or None.
    """
    if not isinstance(cfg, dict) or cfg.get("enabled") is False:
        return cfg
    effort = cfg.get("effort")
    if effort in (None, "none") or not route_effort_rejected(agent, effort):
        return cfg
    key = (getattr(agent, "provider", ""), getattr(agent, "base_url", ""),
           getattr(agent, "model", ""), effort)
    if key not in _suppressed_logged:
        _suppressed_logged.add(key)
        logger.info("%sReasoning effort %s is under this process's rejection-storm cooldown "
                    "for this route — sending no reasoning config (route default) instead "
                    "of re-earning the 400", getattr(agent, "log_prefix", ""), effort)
    else:
        logger.debug("Reasoning effort %s suppressed by the rejection-storm cooldown", effort)
    return None
