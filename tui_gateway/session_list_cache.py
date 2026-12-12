"""Bounded-staleness response caches for the polled session-list surfaces (8919).

``projects.tree``, ``/api/profiles/sessions``, ``/api/sessions`` and the desktop
sidebar ``/api/profiles/sessions/sidebar`` (folded in by t_15ff704c; it used to run
its own hand-rolled blocking cache) fan out over every profile's ``state.db`` (~150
SQL statements plus per-row JSON per call). The SQL itself is 8-49 ms; what makes a
poll take seconds is the Python around it, serialized on the GIL behind every other
gateway thread (measured 2.3-4.2 s/call at 8 threads vs 0.18-0.55 s across processes
— wiki gateway-session-list-gil-bound-2026-12-11). A cache HIT therefore has to do
(almost) no Python: one key lookup, a handful of stats, one defensive copy. That is
the only lever that beats the GIL — a faster rebuild still pays the queue.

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
* a SETTLED signature mismatch at ANY age                -> recompute synchronously
  (a proven write invalidates immediately — this is what keeps a new session and a
  pin visible on the next poll);
* age >= TTL with nothing PROVEN changed                 -> serve the previous value
  and land the recompute on ONE background refresh per key (t_2e52e27b, the roster
  t_defe0b51 shape). The fleet census that forced this: polled stores churn
  continuously (46/60 live samples VOLATILE), so every TTL crossing was an
  unprovable-move read and every crossing made a request pay the full rebuild
  (~2.4 s wall in the gateway: fresh open + GIL convoy). The rebuild still happens —
  off the request path. Serving stale is capped at ``_STALE_SERVE_CAP_FACTOR`` x TTL;
  past the cap (the refresh leg never landed: starved or dead) the request pays
  synchronously, so staleness stays bounded unconditionally;
* ``bust(prefix)`` — the write-side seam of a mutation THIS process just committed —
  drops that profile's entries and advances the cache's bust epoch: the next read
  computes synchronously (a missing entry never stale-serves), and any compute that
  STARTED before the bust (sync or background) discards its pre-write payload instead
  of re-caching over the bust (the pin-race edge the epoch exists for);
* no signature at all (no store to key on)               -> never cache: reading
  nothing costs nothing and a store written later must not hide behind the entry.

The worst-case visibility of a write: a write THIS process made — the Vory write path
— is visible on the very next poll (bust -> synchronous compute); an out-of-process
write to a SETTLED store is visible on the very next poll too (proven change ->
synchronous recompute); an out-of-process write to a CHURNING store is bounded by the
TTL plus one background refresh, capped at 2 x TTL — inside the dashboard's 10 s
staleness budget, and the same bound the roster cache ships.

Per-profile granularity lives in ``PROFILES_SESSION_ROWS``: when the assembled
fan-out response expires, each profile's ``(rows, total)`` slice is re-validated
against ITS OWN signature, so one churning store costs one profile re-read, not the
whole fan-out. That is what makes the recompute path cheap enough for the TTL to
cross every window even under churn. The sidebar composes the same two layers
(``SIDEBAR`` assembled over ``SIDEBAR_SLICES``); note the composed bound: an
assembled refresh leg built from stale-serving slices under sustained churn can
carry one extra stale window (worst case ~2 refresh windows of visible age), while
any SETTLED write cuts in synchronously at every layer. That is the bound this
house already ships for nested caches; a settled store NEVER serves a proven write
stale.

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

#: Stale serving across the TTL crossing is capped at this multiple of the TTL
#: (roster doctrine: a bound that holds even when the background leg never lands).
_STALE_SERVE_CAP_FACTOR = 2.0


def _spawn_refresh(refresh: Callable[[], None]) -> None:
    """Production scheduler for SWR refresh legs: one daemon thread per kick. Bounded
    by the per-key refresh locks (at most one in flight per key) and the cache's own
    entry bound — the roster t_defe0b51 shape. Tests replace this seam to run the leg
    inline."""
    threading.Thread(target=refresh, name="session-list-cache-refresh", daemon=True).start()  # health: allow HX012 -- caller-carried scope would race the explicit bind every refresh closure performs; the leg binds its owning home itself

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
        self._refreshes: dict = {}
        self._refreshes_lock = threading.Lock()
        self._bust_epoch = 0

    def _flight_lock(self, key) -> threading.Lock:
        with self._flights_lock:
            lock = self._flights.get(key)
            if lock is None:
                if len(self._flights) >= self._max:
                    self._flights.clear()  # a dropped lock only costs a duplicated read
                self._flights[key] = lock = threading.Lock()
            return lock

    def _refresh_lock(self, key) -> threading.Lock:
        """The per-key SWR slot: held (non-blocking acquire at kick time) while one
        background refresh is in flight; a busy slot makes expired reads stale-serve
        without spawning a second leg."""
        with self._refreshes_lock:
            lock = self._refreshes.get(key)
            if lock is None:
                if len(self._refreshes) >= self._max:
                    self._refreshes.clear()  # a dropped slot only costs a duplicated refresh
                self._refreshes[key] = lock = threading.Lock()
            return lock

    def bust(self, prefix) -> None:
        """Write-side invalidation for a mutation THIS process just committed: drop
        every entry whose key starts with *prefix* (the profile home for the tree
        cache) and advance the bust epoch, so the next read computes synchronously and
        any compute that started BEFORE the bust discards its pre-write payload
        instead of re-caching it over the bust."""
        with self._lock:
            for key in [k for k in self._entries if k[0] == prefix]:
                self._entries.pop(key, None)
            self._bust_epoch += 1

    def _store_if_current(self, key, signature: tuple, snapshot, epoch: int) -> bool:
        """Store unless the bust epoch advanced since *epoch* was read: a compute that
        started before a bust holds pre-write data and must not re-cache over the entry
        the bust dropped (roster t_defe0b51 invalidation-generation contract)."""
        with self._lock:
            if epoch != self._bust_epoch:
                return False
            self._store_snapshot(key, signature, snapshot)
            return True

    def _read_locked(self, key, signature: tuple):
        """``(verdict, payload)`` — ``"hit"`` fresh, ``"stale"`` SWR material, or
        ``"miss"``. A SETTLED signature change misses at ANY age (proven write:
        synchronous rebuild). LOCK HELD."""
        entry = self._entries.get(key)
        if entry is None:
            return "miss", None
        was, payload, at = entry
        if _signature_changed(was, signature):
            return "miss", None
        age = time.monotonic() - at
        if age < _CACHE_TTL_SECONDS:
            self._entries.move_to_end(key)
            return "hit", copy.deepcopy(payload)
        if age <= _STALE_SERVE_CAP_FACTOR * _CACHE_TTL_SECONDS:
            self._entries.move_to_end(key)
            return "stale", copy.deepcopy(payload)
        self._entries.pop(key, None)  # past the cap: the request pays (bounded staleness)
        return "miss", None

    def _kick_refresh(self, key, compute, cacheable, signature_fn, signature) -> None:
        """One background recompute per key (roster shape): acquire the slot without
        blocking, stamp the signature captured BEFORE the read (optimistic concurrency:
        a settled write landing inside the compute window must leave the entry
        provably stale, not fresh-with-old-payload), and store only while the bust
        epoch is unmoved. Exceptions are logged, never propagated: the stale entry
        keeps serving within the cap and the next poll retries the leg."""
        slot = self._refresh_lock(key)
        if not slot.acquire(blocking=False):
            return
        with self._lock:
            epoch = self._bust_epoch

        def _refresh() -> None:
            try:
                current = signature_fn() if signature_fn is not None else signature
                if current is None:
                    return  # never cache what the signatures cannot vouch for
                payload = compute()
                if cacheable is not None and not cacheable(payload):
                    return
                self._store_if_current(key, current, copy.deepcopy(payload), epoch)
            except Exception:  # health: allow BLE001 -- deliberate background boundary: the stale entry keeps serving and the next poll retries; the full traceback is logged below
                _log.exception("session-list cache background refresh failed for %r", key)
            finally:
                slot.release()

        _spawn_refresh(_refresh)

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
                       *, cacheable: Optional[Callable[[Any], bool]] = None,
                       signature_fn: Optional[Callable[[], Optional[tuple]]] = None) -> Any:
        """``compute()``'s payload, reused while *signature* stays provably unchanged
        for at most the TTL. ``signature=None`` (no store to key on) or TTL<=0 bypass
        the cache entirely. ``cacheable(payload)`` (default: everything) keeps failed
        scans out of the cache. ``signature_fn`` re-stats the stores when a BACKGROUND
        refresh lands, so the refreshed entry rides the CURRENT signature rather than
        the one the expiring read carried in; without it the refresh reuses the
        reader's signature — conservative, never dishonest: a settled write after it
        just costs the next poll its proven-change synchronous recompute.

        Freshness (module docstring, pinned by tests): fresh-and-unchanged serves; a
        SETTLED mismatch computes synchronously at any age; expiry with nothing proven
        changed serves the previous value while ONE background leg per key lands the
        recompute (capped); every store rides the bust epoch."""
        if signature is None or _CACHE_TTL_SECONDS <= 0:
            return compute()
        with self._lock:
            verdict, served = self._read_locked(key, signature)
        if verdict in ("hit", "stale"):
            if verdict == "stale":
                self._kick_refresh(key, compute, cacheable, signature_fn, signature)
            return served
        with self._flight_lock(key):
            with self._lock:
                # Double-check: the flight or refresh we queued behind may have written it.
                verdict, served = self._read_locked(key, signature)
                epoch = self._bust_epoch
            if verdict in ("hit", "stale"):
                return served
            payload = compute()
            if cacheable is not None and not cacheable(payload):
                return payload
            snapshot = copy.deepcopy(payload)
            self._store_if_current(key, signature, snapshot, epoch)
            return payload

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bust_epoch += 1  # a refresh in flight across a clear must not refill it
        with self._flights_lock:
            self._flights.clear()


# One instance per surfaced shape; tests and the (rare) operator reset use reset().
PROJECTS_TREE = ResponseCache()
PROFILES_SESSIONS = ResponseCache()
PROFILES_SESSION_ROWS = ResponseCache(max_entries=_MAX_PROFILE_ROWS_ENTRIES)
API_SESSIONS = ResponseCache()
# The desktop sidebar (t_15ff704c): the assembled recents/cron/messaging payload and
# its per-profile ``(recents, usage, cron, messaging)`` slices, on EXACTLY these same
# rules. This is the fold that turns the sidebar's blocking TTL-crossing refresh
# (measured mean 19.9 s, p95 >= 30 s, 1.87 worker-seconds per wall-second) into the
# stale-while-revalidate shape: the poller gets the last answer immediately and the
# scan lands on one background leg per key.
SIDEBAR = ResponseCache()
SIDEBAR_SLICES = ResponseCache(max_entries=_MAX_PROFILE_ROWS_ENTRIES)

_ALL = (PROJECTS_TREE, PROFILES_SESSIONS, PROFILES_SESSION_ROWS, API_SESSIONS,
        SIDEBAR, SIDEBAR_SLICES)


def reset() -> None:
    """Drop every entry. Test seam and emergency hatch; correctness never depends on
    it (signatures and the TTL already bound staleness)."""
    for cache in _ALL:
        cache.clear()


def bust_profile_tree(profile_home) -> None:
    """Write-side invalidation for ``projects.tree`` and the sidebar after a
    tree-shape mutation THIS process committed (t_2e52e27b hard requirement #2: pin
    returns success and the next tree render shows the pin, or the user is fighting
    a ghost; t_15ff704c extends the same promise to the folded sidebar).

    The tree cache keys on the profile home *string*; the two ways that path reaches
    a handler (``_profile_home``/``_launch_home`` and ``store.scope.profile_dir``)
    differ by exactly one ``resolve()``, so both spellings are busted. Cheap: the
    next poll rebuilds synchronously (the missing-entry path never stale-serves).
    The sidebar's per-profile slices key the same way (home first) and are busted
    per-home; its ASSEMBLED entries are fan-outs over every profile, so no key
    carries a home prefix — the write clears them wholesale, the same cost the
    dashboard mutation reset already pays per write (mutations are rare next to the
    poll storm; one recompute per mutation is the whole cost)."""
    path = Path(profile_home)
    for spelling in dict.fromkeys((str(path), str(path.resolve()))):
        PROJECTS_TREE.bust(spelling)
        SIDEBAR_SLICES.bust(spelling)
    SIDEBAR.clear()
