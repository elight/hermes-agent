"""The ``concurrency:`` config block: one operator intent, three derived caps.

The three concurrency knobs in Hermes consume *different* resources and are
enforced in *different* processes (the kanban dispatcher cap runs in the
dispatcher, ``max_concurrent_sessions`` in the session-admission path,
``delegation.max_concurrent_children`` inside the tool layer, which rejects at
capacity rather than queueing). They are deliberately NOT unified into one
shared counter — the genuinely contended resource (VRAM) is serialized where
it matters, at ``gpud`` admission.

What this module provides instead is ONE config block expressing ONE operator
intent, from which the three numbers are *derived* and each enforced at its
own point::

    concurrency:
      budget: 4                    # "roughly this many concurrent workers"
      max_in_progress: 6           # optional override: kanban dispatcher cap
      max_concurrent_children: 3   # optional override: delegation cap
      max_concurrent_sessions: 0   # optional override: chat surfaces (0 = off)

Precedence rule (uniform across all three surfaces):

    block sub-key  >  concurrency.budget  >  (None: the caller falls back to
    its own legacy key / env var / default — completely unchanged)

Anything inside the block beats anything outside it, including env vars for
delegation. A malformed value logs a warning naming the exact key and is
treated as if absent, so a typo can never crash a boot or silently change a
cap; a wholly-invalid block leaves the legacy resolution untouched.

Derivation per surface (see each enforcement point for the fallback docs):

- kanban dispatcher ``max_in_progress`` — budget maps 1:1: a ready card
  spawns one worker, which is exactly what budget counts.
  Fallback: ``kanban.max_in_progress`` -> memory-derived default
  (``kanban_db_dispatch.resolve_max_in_progress``).
- delegation ``max_concurrent_children`` — budget maps 1:1 for the same
  reason. Fallback: ``delegation.max_concurrent_children`` ->
  ``DELEGATION_MAX_CONCURRENT_CHILDREN`` env -> 10. Note delegation REJECTS
  at capacity (an over-budget fan-out falls back to synchronous execution);
  it does not queue.
- session admission ``max_concurrent_sessions`` — a chat surface is a cheap
  idle socket; a *worker* is the expensive unit budget counts. Budget is
  therefore scaled up by ``SESSION_SURFACE_MULTIPLIER`` so budget=1 never
  locks you out of opening a second chat. 0/null inside the block is an
  explicit disable. Fallback: top-level ``max_concurrent_sessions`` ->
  ``gateway.max_concurrent_sessions``.

This module is pure derivation: it reads a config mapping and returns ints
(or ``None``). It enforces nothing and holds no state — no cross-process
counter is introduced here or anywhere on this path.
"""

from __future__ import annotations

import logging
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)

# A session slot is an idle chat socket; a budget unit is a running worker.
# Surfaces are cheap and workers are not, so the budget scales UP for the
# session cap. Picked deliberately generous; override with
# concurrency.max_concurrent_sessions for exact control.
SESSION_SURFACE_MULTIPLIER = 4

# Read-int statuses. "absent"/"null" are silent; "invalid" warns.
_ABSENT = "absent"
_NULL = "null"
_SET = "set"
_INVALID = "invalid"


def _block(cfg: Any) -> Optional[dict]:
    """The ``concurrency`` mapping, or None when absent/non-dict (treated as
    if the block did not exist — never an error)."""
    if not isinstance(cfg, dict):
        return None
    block = cfg.get("concurrency")
    return block if isinstance(block, dict) else None


def _read_int(block: dict, key: str) -> tuple[str, Optional[int]]:
    """Parse ``block[key]`` like the established legacy coercions do: strings
    are stripped ints, booleans and non-integral floats are invalid, ``null``
    is distinct from absent. Invalid values warn naming the full key path."""
    if key not in block:
        return _ABSENT, None
    raw = block[key]
    if raw is None:
        return _NULL, None
    try:
        if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
            raise ValueError(raw)
        return _SET, int(raw.strip(), 10) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "concurrency config: invalid concurrency.%s=%r (expected an integer); "
            "ignoring it", key, raw,
        )
        return _INVALID, None


def _derive_cap(cfg: Any, sub_key: str) -> Optional[int]:
    """Shared derivation for the 1:1 surfaces (kanban, delegation): sub-key,
    else budget, else None (= caller's legacy path decides)."""
    block = _block(cfg)
    if block is None:
        return None
    for key in (sub_key, "budget"):
        status, value = _read_int(block, key)
        if status == _SET and value is not None:
            if value > 0:
                return value
            logger.warning(
                "concurrency config: concurrency.%s=%r must be >= 1; ignoring it",
                key, value,
            )
        # _NULL / _INVALID / non-positive _SET: fall through to the next key.
    return None


def derive_max_in_progress(cfg: Any) -> Optional[int]:
    """Kanban dispatcher cap from the block; None = fall back to
    ``kanban.max_in_progress`` and the memory-derived default."""
    return _derive_cap(cfg, "max_in_progress")


def derive_max_concurrent_children(cfg: Any) -> Optional[int]:
    """Delegation child cap from the block; None = fall back to
    ``delegation.max_concurrent_children`` / env / default 10."""
    return _derive_cap(cfg, "max_concurrent_children")


def derive_max_concurrent_sessions(cfg: Any) -> tuple[Optional[int], bool]:
    """Session cap from the block as ``(cap, explicit)``.

    ``explicit=True`` means the block decided the outcome — ``cap`` applies,
    or ``cap is None`` means the operator explicitly DISABLED the cap
    (0/null inside the block, matching legacy 0-means-unlimited semantics).
    ``explicit=False`` means no usable block value: fall back to the legacy
    top-level / ``gateway.*`` keys unchanged.
    """
    block = _block(cfg)
    if block is None:
        return None, False
    status, value = _read_int(block, "max_concurrent_sessions")
    if status == _SET and value is not None:
        if value > 0:
            return value, True
        return None, True  # 0/negative inside the block: explicit disable
    if status == _NULL:
        return None, True
    status, value = _read_int(block, "budget")
    if status == _SET and value is not None:
        if value > 0:
            return value * SESSION_SURFACE_MULTIPLIER, True
        logger.warning(
            "concurrency config: concurrency.budget=%r must be >= 1; ignoring it",
            value,
        )
    return None, False
