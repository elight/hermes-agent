"""Bounded-staleness response caches for the three polled session-list surfaces (8919).

``projects.tree``, ``/api/profiles/sessions`` and ``/api/sessions`` fan out over every
profile's ``state.db`` (~150 SQL statements plus per-row JSON per call). The SQL itself
is 8-49 ms; what makes a poll take seconds is the Python around it, serialized on the
GIL behind every other gateway thread (measured 2.3-4.2 s/call at 8 threads vs
0.18-0.55 s across processes — wiki gateway-session-list-gil-bound-2026-12-11). A
cache HIT therefore has to do (almost) no Python: one key lookup, a handful of stats,
one defensive copy. That is the only lever that beats the GIL — a faster rebuild still
pays the queue.

The rules are the two house patterns composed, not invented:

* ``tui_gateway/profile_roster_cache.py`` supplies the per-store signature
  (:func:`store_signature`: ``(name, mtime_ns, size)`` of ``state.db`` + WAL, empty-WAL
  trimmed, :data:`VOLATILE` while a write landed inside the racy mtime window) and the
  single-flight discipline. A signature that has moved INSIDE the racy window cannot
  prove what changed, so the previous value keeps serving — bounded staleness instead
  of a re-read on every poll of a busy store (the 2026-12-04 roster starvation: an
  active gateway kept every store racy, every poll recomputed everything).
* ``/api/profiles/sessions/sidebar`` supplies the TTL value (5.0 s,
  ``profiles._SIDEBAR_CACHE_TTL_SECONDS`` — deliberately not re-invented here), the
  defensive copy on store AND hit, and the never-cache-a-failed-scan rule (an
  ``errors[]`` payload parked in front of a store that has already recovered would
  read as data loss for the whole window).

Freshness of one entry, exactly:

* age < TTL and every store signature unchanged          -> serve (settled stores);
* age < TTL and some signature VOLATILE/None-paired      -> serve (the move cannot be
  proven; staleness stays bounded by the TTL either way);
* age < TTL and a SETTLED signature mismatch             -> recompute (a proven write
  invalidates immediately — this is what keeps a new session visible on the next poll);
* age >= TTL                                             -> recompute (the TTL bounds
  what no signature can see: the 300 s ``is_active`` heuristic recomputed from ``now``,
  a storage-health latch flipping on a store that stopped moving, a profile appearing);
* no signature at all (no store to key on)               -> never cache: reading
  nothing costs nothing and a store written later must not hide behind the entry.

The worst-case visibility of a write is therefore one TTL (5 s) plus one poll — inside
the dashboard's 10 s staleness budget — while an idle fleet re-derives nothing.

Per-profile granularity lives in ``PROFILES_SESSION_ROWS``: when the assembled
fan-out response expires, each profile's ``(rows, total)`` slice is re-validated
against ITS OWN signature, so one churning store costs one profile re-read, not the
whole fan-out. That is what makes the recompute path cheap enough for the TTL to
cross every window even under churn.

Like the roster cache, this is its own module because ``methods_config``'s bodies are
rebound onto ``server.py``'s globals (``method_ctx.bind_module``) — a cache dict
declared there would be written to one copy and read from another.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Optional

from tui_gateway._env import env_float
from tui_gateway.profile_roster_cache import VOLATILE, store_signature
from utils import mtime_is_racy

_log = logging.getLogger(__name__)

# 5.0 s, the sidebar's scan-cache TTL (profiles._SIDEBAR_CACHE_TTL_SECONDS); the env
# knob is an operator kill switch (0 disables every cache here without a deploy), the
# same escape-hatch shape as HERMES_ROSTER_MIN_RECOMPUTE_SECONDS. Parsed at import,
# like the other gateway knobs; tests patch the module attribute.
_DEFAULT_TTL_SECONDS = 5.0
_CACHE_TTL_SECONDS = env_float("HERMES_SESSION_LIST_CACHE_TTL_S", _DEFAULT_TTL_SECONDS)

# Sized like the sidebar's caches (32 assembled responses; its per-profile cache caps at
# 256 slices — ours holds up to ``limit + offset`` rows per entry, so it is capped
# tighter). Eviction is LRU; a dropped entry only costs a recompute.
_MAX_RESPONSE_ENTRIES = 32
_MAX_PROFILE_ROWS_ENTRIES = 128

# Returned by :meth:`ResponseCache.peek` for "no fresh entry" — a distinct object so
# a cached ``None``-adjacent value can never masquerade as a hit (see peek's docstring
# for why None payloads still recomputes, exactly as in ``get_or_compute``).
MISS = object()


def file_signature(path: str | Path) -> Optional[tuple]:
    """``(name, mtime_ns, size)`` of one side file (``projects.db``), :data:`VOLATILE`
    while its mtime is too recent to rule out a same-tick rewrite, None when absent.

    The same shape and racy-window rule :func:`store_signature` applies to session
    stores — ``projects.tree`` groups sessions by project, so a project write moves
    the tree just as much as a session write does.
    """
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    if mtime_is_racy(stat.st_mtime_ns):
        return VOLATILE
    return (Path(path).name, stat.st_mtime_ns, stat.st_size)


def _untrustworthy(sig) -> bool:
    """A signature that cannot prove what the file holds: absent, racy, or a pair
    carrying either (the ``(profile, signature)`` form keys the fan-out's per-profile
    signature tuple)."""
    if sig is None or sig == VOLATILE:
        return True
    return isinstance(sig, tuple) and any(part is None or part == VOLATILE for part in sig)


def _signature_changed(was: tuple, now: tuple) -> bool:
    """Did some store PROVABLY move since ``was`` was taken? Only a settled-to-settled
    mismatch proves it; a racy pairing leaves freshness unprovable and the TTL bounds
    the staleness instead. A length change (a profile appeared or went) is itself a
    proven change of the answer's shape.

    The pairing is deliberately ASYMMETRIC around ``None`` (no store file):
    * stored had a store, now has none — the file backing the cached rows is GONE. That
      is not "freshness unknown", it is the answer's source vanishing; the honest read
      is the failure path (a 503 / an errors row), so this pairing invalidates now.
      (Dashboard contract: a missing store is ``unavailable``, never a silent list.)
    * stored had no store, now has one — the entry served an empty answer; a store
      written after it is picked up at the next TTL crossing, like every other write
      that races the mtime window."""
    if len(was) != len(now):
        return True
    for old_sig, new_sig in zip(was, now):
        if old_sig == new_sig:
            continue
        if _vanished(new_sig):
            return True
        if _untrustworthy(old_sig) or _untrustworthy(new_sig):
            continue
        return True
    return False


def _vanished(sig) -> bool:
    """The store (or one profile's store in the pair form) that is no longer there."""
    return sig is None or (isinstance(sig, tuple) and any(part is None for part in sig))


class ResponseCache:
    """Per-key single-flight response cache with signature invalidation and a TTL cap.

    ``get_or_compute`` is the single-key API. ``peek``/``store`` are the batched
    pair the process-pool fan-out (8909) uses — it cannot hold N per-key flight
    locks around one dispatched batch — and they obey EXACTLY the same freshness
    and deepcopy rules, so one cache never has two sets of
    freshness semantics behind one name. One lock per cache guards the entries, one
    lock per in-flight key collapses concurrent identical misses into a single compute;
    contenders block on the flight (they are AnyIO/RPC pool threads — sleeping there
    holds no GIL work), then read the entry the flight just wrote. Cached values are
    deep-copied on store and on hit: the caller serializes or mutates what it gets, and
    a shared dict behind the lock would let one caller poison every later one (sidebar
    doctrine)."""

    def __init__(self, max_entries: int = _MAX_RESPONSE_ENTRIES):
        self._max = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict = OrderedDict()
        self._flights: dict = {}
        self._flights_lock = threading.Lock()

    def _flight_lock(self, key) -> threading.Lock:
        with self._flights_lock:
            lock = self._flights.get(key)
            if lock is None:
                if len(self._flights) >= self._max:
                    self._flights.clear()  # a dropped lock only costs a duplicated read
                self._flights[key] = lock = threading.Lock()
            return lock

    def _fresh_copy(self, key, signature: tuple):
        """The cached payload under the freshness rule, or None. LOCK HELD."""
        entry = self._entries.get(key)
        if entry is None:
            return None
        was, payload, at = entry
        if time.monotonic() - at >= _CACHE_TTL_SECONDS:
            self._entries.pop(key, None)
            return None
        if _signature_changed(was, signature):
            return None
        self._entries.move_to_end(key)
        return copy.deepcopy(payload)

    def _store_snapshot(self, key, signature: tuple, snapshot) -> None:
        """Insert an already-deep-copied payload. LOCK HELD."""
        self._entries[key] = (signature, snapshot, time.monotonic())
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    def peek(self, key, signature: Optional[tuple]):
        """The cached payload under ``signature`` while the freshness rule holds,
        else :data:`MISS`. Read half of the batched pair: the fan-out peeks every
        slice key before dispatching, so misses execute in one sweep. A ``None``
        payload is indistinguishable from absent here — as in ``get_or_compute``,
        a None answer recomputes every time.

        No flight lock is taken: racing a concurrent ``get_or_compute`` costs a
        duplicated read (both sides write identical values), never a wrong row."""
        if signature is None or _CACHE_TTL_SECONDS <= 0:
            return MISS
        with self._lock:
            hit = self._fresh_copy(key, signature)
        return MISS if hit is None else hit

    def store(self, key, signature: Optional[tuple], payload) -> None:
        """Insert ``payload`` under ``signature``, deep-copied exactly like
        ``get_or_compute``'s write path. Write half of the batched pair; TTL<=0
        and ``signature=None`` obey the same never-cache rules."""
        if signature is None or _CACHE_TTL_SECONDS <= 0:
            return
        snapshot = copy.deepcopy(payload)
        with self._lock:
            self._store_snapshot(key, signature, snapshot)

    def get_or_compute(self, key, signature: Optional[tuple], compute: Callable[[], Any],
                       *, cacheable: Optional[Callable[[Any], bool]] = None) -> Any:
        """``compute()``'s payload, reused while *signature* stays provably unchanged
        for at most the TTL. ``signature=None`` (no store to key on) or TTL<=0 bypass
        the cache entirely. ``cacheable(payload)`` (default: everything) keeps failed
        scans out of the cache."""
        if signature is None or _CACHE_TTL_SECONDS <= 0:
            return compute()
        with self._lock:
            hit = self._fresh_copy(key, signature)
        if hit is not None:
            return hit
        with self._flight_lock(key):
            with self._lock:
                # Double-check: the flight we queued behind may just have written it.
                hit = self._fresh_copy(key, signature)
            if hit is not None:
                return hit
            payload = compute()
            if cacheable is not None and not cacheable(payload):
                return payload
            snapshot = copy.deepcopy(payload)
            with self._lock:
                self._store_snapshot(key, signature, snapshot)
            return payload

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
        with self._flights_lock:
            self._flights.clear()


# One instance per surfaced shape; tests and the (rare) operator reset use reset().
PROJECTS_TREE = ResponseCache()
PROFILES_SESSIONS = ResponseCache()
PROFILES_SESSION_ROWS = ResponseCache(max_entries=_MAX_PROFILE_ROWS_ENTRIES)
API_SESSIONS = ResponseCache()

_ALL = (PROJECTS_TREE, PROFILES_SESSIONS, PROFILES_SESSION_ROWS, API_SESSIONS)


def reset() -> None:
    """Drop every entry. Test seam and emergency hatch; correctness never depends on
    it (signatures and the TTL already bound staleness)."""
    for cache in _ALL:
        cache.clear()
