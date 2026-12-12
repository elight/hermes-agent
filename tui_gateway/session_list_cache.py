"""Bounded-staleness response caches for the three polled session-list surfaces
(8919 gate machinery, 8915 v3 INVALIDATION: the deltas DB).

``projects.tree``, ``/api/profiles/sessions`` and ``/api/sessions`` fan out over every
profile's ``state.db`` (~150 SQL statements plus per-row JSON per call). The SQL itself
is 8-49 ms; what makes a poll take seconds is the Python around it, serialized on the
GIL behind every other gateway thread (measured 2.3-4.2 s/call at 8 threads vs
0.18-0.55 s across processes — wiki gateway-session-list-gil-bound-2026-12-11). A
cache HIT therefore has to do (almost) no Python: one key lookup, a handful of stats,
one defensive copy. That is the only lever that beats the GIL — a faster rebuild still
pays the queue.

8915 v3 (Evan converged design, 2026-12-11) replaced the invalidation MECHANISM:
``state.db``'s own stat gates NOTHING here anymore — that is the entire point. The
gate is the profile's tiny tombstone DB (``persistence.sqlite.deltas``: written only
by membership/identity/first-message transactions, AFTER their state.db commits — the
ORDERING RULE enforced at the holder choke point), and the poll gate is one
``stat()`` of it: unchanged → serve cached rows with ZERO queries to that profile;
message storms are invisible BY CONSTRUCTION. When the gate moves,
:func:`observe_gate` CONSUMES the tombstones in one BEGIN IMMEDIATE read+clear and
re-stats AFTER its own write (own-write churn must not read as an event), so the
caller rebuilds that profile — and that profile only (per-profile slice entries make
the fan-out cost exactly "profiles that changed").

Freshness of one entry, exactly:

* gate settled-equal and age < TTL                      -> serve (settled gate);
* gate MOVED (or raced within the mtime tick — racy-treats-as-changed; the consume is
  a µs transaction, so this tolerance is free where mtime granularity lies) ->
  rebuild that profile now: a committed list-visible write is visible next poll;
* age >= the backstop TTL                               -> recompute anyway. The TTL
  is now ONLY the backstop for an audit DRIFT (a writer site that forgot its tap) and
  for facts no tombstone carries (the health latch flipping on a store that stopped
  moving, a profile appearing); physics is gated, not polled. Default 180 s (the
  card's 120-300 s band): one cheap scan per profile per backstop replaces the old
  5 s TTL's hundreds; the wall-clock fields the old short TTL protected (is_active)
  are re-stamped from cached row fields at response assembly instead;
* a failed scan is never cached (the error shapes must stay immediately live), and
  a profile without a ``state.db`` has nothing to key on (None signature);
* ``HERMES_SESSION_LIST_CACHE_TTL_S=0`` (or negative) bypasses every cache — the
  kill switch keeps its 8919 meaning.

The projects sidecar (``projects.db``) keeps its file signature on the surfaces that
read it: it is not touched by message traffic, so its stat is honest in this design,
and project association lives THERE.

The rules remain the two house patterns composed: ``profile_roster_cache``'s
single-flight discipline and defensive copy, and the sidebar's never-cache-a-failed-
scan rule (an ``errors[]`` payload parked in front of a store that recovered reads as
data loss). Like the roster cache, this is its own module because ``methods_config``'s
bodies are rebound onto ``server.py``'s globals (``method_ctx.bind_module``) — a cache
dict declared there would be written to one copy and read from another.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Optional, Union

from tui_gateway._env import env_float
from tui_gateway.profile_roster_cache import VOLATILE, store_signature
from utils import mtime_is_racy

_log = logging.getLogger(__name__)

# The backstop window: what an AUDIT DRIFT costs, not what physics costs. The card's
# band is 120-300 s; 180 sits mid-band. The env knob remains the operator kill switch
# (0 disables every cache here without a deploy) and now also tunes the backstop.
# Parsed at import, like the other gateway knobs; tests patch the module attribute.
_DEFAULT_TTL_SECONDS = 180.0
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


# ── the deltas gate (8915 v3) ───────────────────────────────────────────────
# Process-wide per-profile gate observation. ONE consumer per event: the first
# surface to observe a moved gate CONSUMES the tombstones (BEGIN IMMEDIATE read +
# clear) and re-stats after its own write; every other surface compares against the
# post-consume signature the registry returns, so a single membership change costs
# one consume, not one per cache. Signatures are (mtime_ns, size, ino, healthy) —
# the inode catches delete+recreate inside one mtime tick; healthy=False marks a
# damaged deltas DB that was repaired to empty, forcing one cold rebuild.

_GATE_SEEN: dict[str, tuple] = {}
_GATE_TRUNCATED: set[str] = set()
_GATE_LOCKS: dict[str, threading.Lock] = {}
_GATE_LOCKS_LOCK = threading.Lock()


def _gate_lock(path_key: str) -> threading.Lock:
    with _GATE_LOCKS_LOCK:
        lock = _GATE_LOCKS.get(path_key)
        if lock is None:
            if len(_GATE_LOCKS) > 512:
                _GATE_LOCKS.clear()  # dropped locks only allow a duplicated consume
            _GATE_LOCKS[path_key] = lock = threading.Lock()
        return lock


def _consume_quiet(state_db_path) -> tuple[None | list[str], bool]:
    """Consume the deltas DB until QUIET. Returns ``(ids, healthy)``; ``ids is None``
    means DEFERRED (locked deltas DB): nothing is considered consumed and the caller
    must NOT record the gate signature — retry next poll.

    QUIET matters: a tapper can commit BETWEEN our consume's COMMIT and the re-stat
    below (the state.db commit happened before its tombstone, so the cold refetch of
    this poll already includes its row — but the tombstone row is still sitting in the
    table while the stat now reads as "recorded"). Without the sweep that late id is
    invisible until the backstop TTL — the exact miss the gate exists to prevent. The
    quiet answer costs one tiny EXISTS probe, and this whole path only runs on a real
    gate move (a membership-scale, rare event)."""
    from persistence_assembly import consume_session_deltas, session_deltas_dirty
    ids, healthy = consume_session_deltas(state_db_path)
    if ids is None:
        return None, healthy
    if ids:
        for _ in range(3):  # bounded: an adversarial tapper only delays us; the TTL backstop covers
            if not session_deltas_dirty(state_db_path):
                break
            more, ok = consume_session_deltas(state_db_path)
            if more is None:
                return None, ok
            if not ok:
                return [], False
    return ids, healthy


def observe_gate(state_db_path: Path | str) -> Optional[tuple]:
    """The current gate signature of a profile's store — the value every surface puts
    in its cache signature — or None when the profile has no ``state.db`` (the
    existing never-cache-without-a-store rule).

    Stateful by design: the first observation of a profile in this process TRUNCATES
    the deltas DB BEFORE the cold scan (the STARTUP ORDERING RULE — tombstones created
    during the build post-date the truncate and survive; erased ones belong to
    pre-snapshot changes the scan already includes; truncating AFTER the build would
    erase events that landed during the seconds-long build window). Afterwards, a
    settled gate change (or any racy gate) consumes and re-stats; a settled equal gate
    costs one ``stat()`` and touches nothing."""
    from persistence_assembly import (deltas_gate_signature, session_deltas_dirty,
                                      truncate_session_deltas)
    db = Path(state_db_path)
    if not db.exists():
        return None
    key = str(db)
    with _gate_lock(key):
        raw = deltas_gate_signature(db)
        if raw is None or key not in _GATE_TRUNCATED:
            # FIRST SIGHT (or the file vanished under us): the STARTUP ORDERING RULE —
            # truncate/create BEFORE any cold scan reads this store. Tombstones written
            # after this point post-date the snapshot the scan takes; the ones this
            # truncate erases belong to changes the scan already includes. A store
            # deleted and re-created under the same name re-enters through here.
            truncate_session_deltas(db)
            _GATE_TRUNCATED.add(key)
            raw = deltas_gate_signature(db)
        if raw is None:
            # The deltas file cannot live beside this store (read-only profile dir):
            # degrade THIS profile's gate to the 8919 state.db signature — correct,
            # just storm-visible, exactly what every profile did before v3.
            return ("fallback-store", *store_signature(db.parent))
        seen = _GATE_SEEN.get(key)
        healthy = True
        if seen is None or raw != seen:
            consumed, healthy = _consume_quiet(db)
            if consumed is None:
                # Deferred (locked): the tombstones are still in the table. Serve on
                # the PREVIOUS signature and do NOT record the moved stat — the next
                # poll re-enters this branch and retries. Recording it would swallow
                # the pending events until the backstop TTL.
                return None if seen is None else (*seen, True)
            if not healthy:
                _log.warning("deltas gate: repaired damaged deltas DB for %s (cold rebuild)", db)
            # Re-stat AFTER the consume's own write: own-write churn must not read as
            # an event on the next poll (the card's step-3 rule).
            after = deltas_gate_signature(db)
            if after is not None:
                raw = after
        elif mtime_is_racy(raw[0]):
            # The stat sits inside the mtime-racy window: a commit in the SAME tick as
            # the last recorded stat hides behind an unchanged (mtime,size,ino). Ask
            # the table (one tiny open — and message traffic never puts the gate in
            # this window, so it is rare by construction). Not dirty -> serve on and
            # DO NOT consume: a consume's commit bookkeeping moves the gate mtime and
            # would invalidate the very entry it just cleared (self-sustaining flap —
            # measured on this box, 2026-12-11).
            if session_deltas_dirty(db):
                consumed, healthy = _consume_quiet(db)
                if consumed is None:
                    return None if seen is None else (*seen, True)
                after = deltas_gate_signature(db)
                if after is not None:
                    raw = after
        _GATE_SEEN[key] = raw
        return (*raw, healthy)


def gate_state_for_tests() -> tuple[dict, set]:
    """Registry internals for test assertions (observed signatures, truncated set)."""
    return _GATE_SEEN, _GATE_TRUNCATED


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
    """Drop every entry AND the gate registry. Test seam and emergency hatch;
    correctness never depends on it (signatures and the TTL already bound
    staleness). The gate registry must drop with the caches: a test harness that
    rebuilds stores under the same paths needs a fresh first-sight truncate, not a
    remembered signature for a file that no longer exists."""
    for cache in _ALL:
        cache.clear()
    _GATE_SEEN.clear()
    _GATE_TRUNCATED.clear()
