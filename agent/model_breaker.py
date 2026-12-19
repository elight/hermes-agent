"""Disk shadow of the stale-call circuit breaker, for the model picker (t_48cfee67).

The cross-turn breaker (``agent.chat_completion_helpers``) lives on the agent instance:
only the wedged session knows its streak. ``model.options`` is built in the gateway
process from disk caches only, so a picker could never say "this model is benched".
This module is that missing channel: the session side records a bench when its streak
crosses the give-up threshold, and the picker reads the state back — read-only, no
network, one small JSON file, so the cached picker path stays cached.

Shape (``$HERMES_HOME/model_breaker.json``, written atomically under a sidecar lock so
several session processes can share one profile):

    {"version": 1, "benches": [{"provider": "custom:gpud", "model": "claude-sub/x",
                                "streak": 5, "opened_at": <epoch>, "backoff_until": <epoch>}]}

Recovery is the classic half-open step: an entry simply stops being live at
``backoff_until`` unless new stale kills re-anchor it. Nothing "closes" a bench from a
success elsewhere — the reset sites of the session breaker are ambiguous (a route switch
resets the streak of the route being LEFT, which says nothing about the benched one), and
a wrong clear would advertise a dead model as healthy. An expired window costs one
probe attempt; a wrong clear costs a wedged turn.

Visibility only: nothing here blocks a route from serving the model. The picker decides
whether to label or hide the row (Evan's toggle lives client-side).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home
from utils import env_float

logger = logging.getLogger(__name__)

STATE_FILENAME = "model_breaker.json"
DEFAULT_BACKOFF_SECONDS = 300.0
MIN_BACKOFF_SECONDS = 30.0
MAX_BACKOFF_SECONDS = 3600.0

# Same lock pattern as hermes_cli/plugins_state.py: a thread lock per resolved path
# plus fcntl/msvcrt on a SIBLING file, because the atomic replace changes the inode.
_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}


def _now() -> float:
    """Wall clock seam (tests inject a fake time)."""
    return time.time()


def state_path() -> Path:
    """Profile-scoped bench file. Resolved per call: the gateway serves many profiles with
    a context-local home, and workers run with ``HERMES_HOME`` set to their own profile."""
    return Path(get_hermes_home()) / STATE_FILENAME


def _backoff_seconds() -> float:
    value = env_float("HERMES_MODEL_BENCH_BACKOFF_SECONDS", DEFAULT_BACKOFF_SECONDS)
    return max(MIN_BACKOFF_SECONDS, min(MAX_BACKOFF_SECONDS, value))


def _giveup_threshold() -> int:
    # Late import: the breaker threshold is defined next to the stale-call policy, and
    # this module stays a leaf so the hot helpers path can reach it cheaply.
    from agent.chat_completion_local import stale_giveup
    return stale_giveup()


@contextlib.contextmanager
def _locked_state(path: Path):
    lock_path = path.with_name(f".{path.name}.lock")
    with _LOCKS_GUARD:
        thread_lock = _THREAD_LOCKS.setdefault(
            str(lock_path.resolve(strict=False)), threading.RLock())
    with thread_lock:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+b") as handle:
            if os.name == "nt":  # pragma: no cover - exercised on Windows CI
                import msvcrt
                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":  # pragma: no cover - exercised on Windows CI
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _sane(entry: Any) -> bool:
    return bool(
        isinstance(entry, dict)
        and isinstance(entry.get("provider"), str) and entry["provider"].strip()
        and isinstance(entry.get("model"), str) and entry["model"].strip()
        and isinstance(entry.get("opened_at"), (int, float))
        and isinstance(entry.get("backoff_until"), (int, float)))


def _read_entries(path: Path) -> list[dict]:
    """Stored benches, sanitised. A missing, unreadable or corrupt file reads as empty:
    the bench is telemetry for a label and must never break a picker or a session."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    benches = raw.get("benches") if isinstance(raw, dict) else None
    if not isinstance(benches, list):
        return []
    return [dict(e) for e in benches if _sane(e)]


def _key(entry: dict) -> tuple[str, str]:
    return (str(entry["provider"]).strip().lower(), str(entry["model"]).strip().lower())


def note_stale(agent) -> None:
    """Bump ``agent._consecutive_stale_streams``; at/over the give-up threshold, record
    the agent's current ``(provider, model)`` as benched. Never raises — it replaces the
    suppressed attribute assignment of ``_bump_stale_streak`` on the response path."""
    try:
        try:
            streak = int(getattr(agent, "_consecutive_stale_streams", 0) or 0) + 1
        except (TypeError, ValueError):
            streak = 1
        agent._consecutive_stale_streams = streak
        giveup = _giveup_threshold()
        if giveup <= 0 or streak < giveup:
            return
        provider = str(getattr(agent, "provider", "") or "").strip().lower()
        model = str(getattr(agent, "model", "") or "").strip()
        if provider and model:
            _record_bench(provider, model, streak)
    except Exception:  # health: allow BLE001 -- a bench shadow must never reach the caller
        logger.debug("Model breaker record failed", exc_info=True)


def _record_bench(provider: str, model: str, streak: int) -> None:
    path = state_path()
    now = _now()
    backoff_until_new = now + _backoff_seconds()
    key = (provider, model.lower())
    with _locked_state(path):
        entries = [e for e in _read_entries(path) if float(e.get("backoff_until", 0)) > now]
        prior = next((e for e in entries if _key(e) == key), None)
        if prior is not None and float(prior["backoff_until"]) > now:
            opened_at = min(float(prior["opened_at"]), now)
            backoff_until = max(backoff_until_new, float(prior["backoff_until"]))
        else:
            opened_at, backoff_until = now, backoff_until_new
        entries = [e for e in entries if _key(e) != key]
        entries.append({"provider": provider, "model": model, "streak": int(streak),
                        "opened_at": opened_at, "backoff_until": backoff_until})
        _atomic_write(path, {"version": 1, "benches": entries})


def _atomic_write(path: Path, payload: dict) -> None:
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


def read_live() -> list[dict]:
    """Benches still open right now (a fresh, corrupt or all-expired file reads as [])."""
    now = _now()
    out = []
    for entry in _read_entries(state_path()):
        with contextlib.suppress(ValueError, TypeError):
            if float(entry["backoff_until"]) > now:
                out.append(entry)
    return out
