"""Lock discipline: ``SessionStore._lock`` must never be held across a state.db write.

The 2026-12-06 17:53 UTC gateway restart (card t_7c5ed02d) was the loop-liveness
watchdog doing its job: a turn thread held ``_lock`` inside
``replace_routing_entries`` (a whole-index rewrite waiting on the state.db writer)
while ``cron.submit`` ran ``publish_local_session`` on the owner loop, which takes
``_lock`` synchronously. The loop stalled >30 s, exit 75, every client dropped.

These tests pin the contract the fix established:

* a full-index write in flight must leave ``_lock`` free (the loop can always
  take it in well under its own liveness budget);
* writers landing out of order still leave the NEWEST generation persisted —
  the stale-write protection ``_persist_routing_data`` was built for;
* the owner-loop lock handoff refuses with a retryable ``runtime_busy``
  instead of stalling;
* a fast-path single-row UPSERT or a local-reset bindings write in flight
  must likewise leave ``_lock`` free (t_29986836): the candidate is persisted
  BEFORE it is published, but the persist itself runs off the lock;
* the watchdog's JSON record names where the loop was stuck.
"""
from __future__ import annotations

import json
import sys
import threading
import time

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore


def _source(user_id: str) -> SessionSource:
    return SessionSource(
        platform=Platform.LOCAL,
        chat_id="cli",
        chat_name="CLI",
        chat_type="dm",
        user_id=user_id,
    )


def _make_store(tmp_path, monkeypatch) -> SessionStore:
    # Same pin as test_routing_save_fast_path: routing lives in HERMES_HOME's
    # state.db; point it at tmp so the test writes nothing real.
    import hermes_constants

    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    return SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())


def _block_first_full_write(store: SessionStore, monkeypatch):
    """Park the first whole-index write inside ``replace_routing_entries``.

    Returns ``(entered, release, generations)``: ``entered`` fires once the fake
    is inside the write (holding whatever the caller still holds), ``release``
    lets it finish, ``generations`` records the generation of every write that
    actually ran (appended before the call, by the test-side wrapper).
    """
    routing = store._routing_persistence.routing
    real_replace = routing.replace_routing_entries
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    generations: list[int] = []

    def slow_replace(data, *, routing_scope=None, **kw):
        calls["n"] += 1
        generations.append(store._routing_generation)
        if calls["n"] == 1:
            entered.set()
            assert release.wait(timeout=15), "test released the blocked write too late"
        return real_replace(data, routing_scope=routing_scope, **kw)

    monkeypatch.setattr(routing, "replace_routing_entries", slow_replace)
    return entered, release, generations


def _threads_in(function_name: str, wanted: int) -> bool:
    """True when ``wanted`` threads are currently inside ``function_name``."""
    for frame in sys._current_frames().values():
        count = 0
        for _ in range(40):  # bounded walk; nobody nests _update_entry 40 deep
            if frame is None:
                break
            if frame.f_code.co_name == function_name:
                count += 1
                if count >= wanted:
                    return True
            frame = frame.f_back
    return False


class TestLockFreeWhileWriteInFlight:
    def test_full_index_write_leaves_the_store_lock_free(self, tmp_path, monkeypatch):
        """The card's acceptance test, loop-thread probe form.

        A turn thread parks inside the routing-index write. The (test) main
        thread stands in for the owner loop and must be able to take
        ``store._lock`` in under 100 ms — while the write is STILL blocked.
        Red on the pre-fix store: ``_update_entry`` held ``_lock`` across
        ``_save()`` — the probe times out and ``got`` is False.
        """
        store = _make_store(tmp_path, monkeypatch)
        entry = store.get_or_create_session(_source("user-a"))
        entered, release, _ = _block_first_full_write(store, monkeypatch)

        turn = threading.Thread(
            target=lambda: store._update_entry(
                entry.session_key, lambda e: setattr(e, "suspended", True)),
            name="turn-thread",
        )
        turn.start()
        assert entered.wait(timeout=10), "turn thread never reached the routing write"
        try:
            t0 = time.monotonic()
            got = store._lock.acquire(timeout=0.1)
            probe_ms = (time.monotonic() - t0) * 1000.0
            if got:
                store._lock.release()
            assert got, "store._lock stayed held across the routing-index write"
            assert probe_ms < 100, f"loop-thread lock handoff took {probe_ms:.0f} ms"
        finally:
            release.set()
            turn.join(timeout=15)

        assert not turn.is_alive()
        assert store._entries[entry.session_key].suspended is True
        store.close_all_db_handles()

    def test_deferred_sites_persist_after_release(self, tmp_path, monkeypatch):
        """``switch_session`` routes through ``_replace_route_locked``, which cannot
        persist while its caller holds ``_lock``. The write must still land — the
        acquirer persists on releasing the lock (durability cannot regress)."""
        store = _make_store(tmp_path, monkeypatch)
        entry = store.get_or_create_session(_source("user-a"))
        child = store.get_or_create_session(_source("user-b"))

        store.switch_session(entry.session_key, child.session_id)

        persistence = store.persistence
        assert persistence is not None
        rows = persistence.routing.load_routing_entries(routing_scope=store._routing_scope())
        assert json.loads(rows[entry.session_key])["session_id"] == child.session_id
        store.close_all_db_handles()


class TestStaleWriteProtection:
    def test_out_of_order_writes_leave_the_newest_generation_persisted(
            self, tmp_path, monkeypatch):
        """Two concurrent full-index writers whose disk writes finish out of order
        must still leave the newest snapshot durable.

        The test holds ``_save_lock`` so both writers allocate generations and
        park before their writes; releasing lets them race for the writer. Whichever
        order the writes execute in, the persisted generation must end at the last
        one allocated and both mutations must be durable.
        """
        store = _make_store(tmp_path, monkeypatch)
        a = store.get_or_create_session(_source("user-a"))
        b = store.get_or_create_session(_source("user-b"))
        _entered, release, generations = _block_first_full_write(store, monkeypatch)

        save_lock = store._lazy("_save_lock", threading.Lock)
        save_lock.acquire()
        parked = []

        def worker(entry):
            store._update_entry(entry.session_key, lambda e: setattr(e, "suspended", True))
            parked.append(entry.session_key)

        threads = [threading.Thread(target=worker, args=(e,), name=f"upd-{i}")
                   for i, e in enumerate((a, b))]
        try:
            for t in threads:
                t.start()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not _threads_in("_persist_routing_data", 2):
                time.sleep(0.01)
        finally:
            save_lock.release()
            release.set()  # the first write to arrive is the parked one; let it through
        for t in threads:
            t.join(timeout=15)
            assert not t.is_alive()

        assert store._persisted_routing_generation == store._routing_generation, (
            "a stale generation overwrote a newer persisted one "
            f"(persisted={store._persisted_routing_generation}, "
            f"latest={store._routing_generation})")
        assert generations == sorted(generations), "full writes ran out of generation order"

        persistence = store.persistence
        assert persistence is not None
        rows = persistence.routing.load_routing_entries(routing_scope=store._routing_scope())
        assert json.loads(rows[a.session_key])["suspended"] is True
        assert json.loads(rows[b.session_key])["suspended"] is True
        store.close_all_db_handles()


class TestLoopLockDeadline:
    def test_store_lock_refuses_with_retryable_runtime_busy(self, tmp_path, monkeypatch):
        from persistence.core.errors import AuthorityRefusal

        import gateway.session_local_recovery as lrec
        monkeypatch.setattr(lrec, "_LOOP_STORE_LOCK_TIMEOUT_S", 0.2)

        store = _make_store(tmp_path, monkeypatch)
        store._lock.acquire()
        try:
            t0 = time.monotonic()
            with pytest.raises(AuthorityRefusal) as excinfo:
                with lrec._store_lock_or_busy(store):
                    pytest.fail("must not enter while the lock is held")
            waited = time.monotonic() - t0
            assert excinfo.value.reason == "runtime_busy"
            assert 0.15 <= waited < 3.0, f"refusal took {waited:.2f}s"
        finally:
            store._lock.release()

        with lrec._store_lock_or_busy(store):  # uncontended: entered normally
            pass
        store.close_all_db_handles()

    def test_warm_reclaim_refuses_with_retryable_runtime_busy(self, tmp_path, monkeypatch):
        """The warm re-claim branch of ``publish_local_session`` is on the owner loop.

        A ``cron.submit`` claim for a session that is already live, whose route the
        loaded store cannot see, takes this branch. A worker thread parks holding
        ``_lock`` across state.db-writer-queued I/O (the disclosed
        ``_save_entry(lock_held=True)`` fast path): the loop must answer retryable
        ``runtime_busy``, not block. Red on the bare ``with store._lock`` warm
        branch — the loop thread is still parked when the join bound expires.
        """
        from gateway.session_authority import LiveSession
        from persistence.core.errors import AuthorityRefusal

        import gateway.session_local_recovery as lrec
        monkeypatch.setattr(lrec, "_LOOP_STORE_LOCK_TIMEOUT_S", 0.2)

        store = _make_store(tmp_path, monkeypatch)
        entry = store.get_or_create_session(_source("user-a"))
        route, sid = entry.session_key, entry.session_id

        class _Runner:  # only .session_store, .session_authorities and .adapters are reached here
            session_authorities = None

        class _Authority:  # publish_local_session's surface: runner, sessions, profile_id
            profile_id = "test"

        runner = _Runner()
        runner.session_store = store
        runner.adapters = {}
        authority = _Authority()
        authority.runner = runner
        source = _source("user-a")
        authority.sessions = {sid: LiveSession(source, route)}
        adapter = lrec.local_adapter(authority)
        adapter.register_source(source)
        policy = {"yolo": False}  # stored policy as restored; the branch compares by value
        adapter.policies[source.chat_id] = policy
        # A route the loaded store cannot see: the warm re-claim's rebuild path, the
        # one shape of this branch that writes and therefore must take the lock.
        del store._entries[route]
        prepared = ({"session_id": sid, "lineage": [sid]}, source, route, entry, policy)

        parked = threading.Event()
        release = threading.Event()

        def fast_path_holder():
            store._lock.acquire()
            try:
                parked.set()
                assert release.wait(timeout=15), "test released the parked holder too late"
            finally:
                store._lock.release()

        holder = threading.Thread(target=fast_path_holder, name="fastpath-holder")
        holder.start()
        assert parked.wait(timeout=10), "holder thread never took the store lock"

        outcome = {}

        def owner_loop():  # stands in for the owner loop the 17:53 stall froze
            try:
                outcome["ref"] = lrec.publish_local_session(authority, sid, prepared)
            except AuthorityRefusal as exc:
                outcome["refusal"] = exc

        loop_thread = threading.Thread(target=owner_loop, name="owner-loop")
        loop_thread.start()
        try:
            # 3 s bound vs the 0.2 s deadline: the refusal lands in ms; a bare
            # ``store._lock`` acquire is still parked here (the holder is held until
            # ``release``, which only the finally performs).
            loop_thread.join(timeout=3.0)
            assert not loop_thread.is_alive(), (
                "warm re-claim stalled the owner loop on store._lock (no deadline)")
        finally:
            release.set()
            holder.join(timeout=15)
            loop_thread.join(timeout=15)

        refusal = outcome.get("refusal")
        assert refusal is not None, f"expected a runtime_busy refusal, got {outcome!r}"
        assert refusal.reason == "runtime_busy"
        assert route not in store._entries, "a refused publish must not mutate the store"

        # Over-refusal guard: with the lock free the same claim publishes normally.
        ref = lrec.publish_local_session(authority, sid, prepared)
        assert ref.session_id == sid
        assert store._entries[route].session_id == sid
        store.close_all_db_handles()


class TestWatchdogNamesTheStall:
    def test_loop_stack_frames_name_the_innermost_frames(self):
        from gateway.shutdown_watchdog import _loop_stack_frames

        def stuck_here():
            return _loop_stack_frames(threading.get_ident())

        frames = stuck_here()
        assert frames, "the running thread produced no stack"
        assert "stuck_here" in frames[0], f"innermost frame is {frames[0]!r}"

    def test_loop_stack_frames_of_a_dead_thread_are_empty(self):
        from gateway.shutdown_watchdog import _loop_stack_frames

        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        assert _loop_stack_frames(dead.ident) == []
        assert _loop_stack_frames(None) == []

    def test_fire_snapshot_carries_the_loop_stack(self, tmp_path, monkeypatch):
        """The JSON header record — the machine-readable one — must name where the
        loop was stuck; today the stacks reach only the dump body/journal."""
        from gateway import shutdown_watchdog as w

        monkeypatch.setattr(w, "get_shutdown_watchdog_dump_path",
                            lambda *a, **k: tmp_path / "dump.log")
        captured = {}

        def fake_dump(path, *, delay_s, snapshot, **kw):
            captured["snapshot"] = snapshot

        monkeypatch.setattr(w, "_write_watchdog_dump", fake_dump)
        stop = threading.Event()
        assert w._run_liveness_forensics(
            stop, strikes=3, exit_code=75, probe_interval=10.0, probe_timeout=10.0,
            loop_thread_id=threading.get_ident()) is True
        stack = captured["snapshot"]["loop_stack"]
        assert stack and "test_fire_snapshot_carries_the_loop_stack" in " ".join(stack)
        assert captured["snapshot"]["strikes"] == 3


# ---------------------------------------------------------------------------
# Fast-path publishes (t_29986836): the ``_save_entry(lock_held=True)`` sites
# and the local-reset bindings write must not hold _lock across their writes.
# ---------------------------------------------------------------------------


def _block_first_fast_upsert(store: SessionStore, monkeypatch):
    """Park the first single-row routing UPSERT inside ``upsert_routing_entry``.

    Returns ``(entered, release)``: ``entered`` fires once the fake is inside
    the write (holding whatever the caller still holds), ``release`` lets it
    finish. The one-UPSERT parking mirrors ``_block_first_full_write`` for the
    fast path."""
    routing = store._routing_persistence.routing
    real_upsert = routing.upsert_routing_entry
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    def slow_upsert(session_key, entry_json, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            assert release.wait(10.0), "parked fast-path UPSERT never released"
        return real_upsert(session_key, entry_json, **kw)

    monkeypatch.setattr(routing, "upsert_routing_entry", slow_upsert)
    return entered, release


def _probe_lock(store: SessionStore):
    """Try to take ``_lock`` the way the owner loop does; return the result and
    how long the acquire took. Never blocks past 0.1 s."""
    t0 = time.perf_counter()
    acquired = store._lock.acquire(timeout=0.1)
    held_for = time.perf_counter() - t0
    if acquired:
        store._lock.release()
    return acquired, held_for


class _StubLocalAuthority:
    """Stand-in for the persistence handle ``reset_local_session`` writes through."""

    class _Scope:
        hermes_home_key = "stub"

    class _Bindings:
        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()
            self.calls: list[dict] = []

        def reset_target(self, **kw):
            self.calls.append(kw)
            self.entered.set()
            assert self.release.wait(10.0), "parked bindings write never released"

    def __init__(self):
        self.scope = self._Scope()
        self.bindings = self._Bindings()


class TestFastPathLeavesLockFree:
    """The per-turn fast paths queue behind the state.db writer mutex too.

    Under the contention that killed the gateway (2026-12-06 17:53) a SINGLE
    parked row write must not become a loop stall: ``mark_turn_active``,
    ``set_prompt_pin`` and the local-reset ``reset_target`` all persisted
    while their caller held ``_lock``. The candidate-before-publish ordering
    survives (these tests assert it); only the lock hold moves."""

    def test_mark_turn_active_upsert_leaves_the_store_lock_free(self, tmp_path, monkeypatch):
        store = _make_store(tmp_path, monkeypatch)
        entry = store.get_or_create_session(_source("fast-mark"))
        key = entry.session_key
        entered, release = _block_first_fast_upsert(store, monkeypatch)
        failures: list[str] = []
        published: dict = {}

        def _worker():
            try:
                published["token"] = store.mark_turn_active(key)
            except Exception as exc:  # reported via failures
                failures.append(f"worker raised {exc!r}")

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        assert entered.wait(5.0), "fast-path UPSERT never ran"
        acquired, held_for = _probe_lock(store)
        unpublished = None
        if acquired:
            with store._lock:
                unpublished = store._entries[key].active_turn_token is None
        release.set()
        t.join(5.0)

        assert not t.is_alive(), "mark_turn_active never finished after release"
        assert failures == []
        assert acquired, (
            f"mark_turn_active held _lock across a parked single-row UPSERT "
            f"(probe blocked {held_for:.3f}s)")
        # Candidate-before-publish, now off the lock: while the gate write is
        # still in flight the marker must NOT yet be visible in memory.
        assert unpublished is True, "marker was published before its UPSERT landed"
        token = published["token"]
        assert token
        with store._lock:
            assert store._entries[key].active_turn_token == token
        row = store._routing_persistence.routing.load_routing_entries(
            routing_scope=store._routing_scope())[key]
        assert json.loads(row)["active_turn_token"] == token

    def test_set_prompt_pin_upsert_leaves_the_store_lock_free(self, tmp_path, monkeypatch):
        store = _make_store(tmp_path, monkeypatch)
        entry = store.get_or_create_session(_source("fast-pin"))
        key = entry.session_key
        pin = {"version": 1, "context_key": "ctx", "context_prompt": "durable prompt",
               "redact_pii": False}
        entered, release = _block_first_fast_upsert(store, monkeypatch)
        failures: list[str] = []
        published: dict = {}

        def _worker():
            try:
                published["ok"] = store.set_prompt_pin(key, pin, expected_session_id=entry.session_id)
            except Exception as exc:  # reported via failures
                failures.append(f"worker raised {exc!r}")

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        assert entered.wait(5.0), "fast-path UPSERT never ran"
        acquired, held_for = _probe_lock(store)
        unpublished = None
        if acquired:
            with store._lock:
                unpublished = store._entries[key].prompt_pin is None
        release.set()
        t.join(5.0)

        assert not t.is_alive(), "set_prompt_pin never finished after release"
        assert failures == []
        assert acquired, (
            f"set_prompt_pin held _lock across a parked single-row UPSERT "
            f"(probe blocked {held_for:.3f}s)")
        assert unpublished is True, "pin was published before its UPSERT landed"
        assert published["ok"] is True
        with store._lock:
            assert store._entries[key].prompt_pin["context_key"] == "ctx"
        row = store._routing_persistence.routing.load_routing_entries(
            routing_scope=store._routing_scope())[key]
        assert json.loads(row)["prompt_pin"]["context_prompt"] == "durable prompt"

    def test_local_reset_binding_write_leaves_the_store_lock_free(self, tmp_path, monkeypatch):
        """Scope item 2: ``reset_local_session`` ran ``bindings.reset_target``
        (a state.db transaction) while ``reset_session`` held ``_lock``."""
        store = _make_store(tmp_path, monkeypatch)
        entry = store.get_or_create_session(_source("local-reset"))
        authority = _StubLocalAuthority()
        monkeypatch.setattr(store, "_persistence_for_key", lambda session_key: authority)
        monkeypatch.setattr(store, "_local_authority_epoch", 1, raising=False)
        failures: list[str] = []
        result: dict = {}

        def _worker():
            try:
                result["entry"] = store.reset_session(entry.session_key)
            except Exception as exc:  # reported via failures
                failures.append(f"worker raised {exc!r}")

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        assert authority.bindings.entered.wait(5.0), "bindings.reset_target never ran"
        acquired, held_for = _probe_lock(store)
        not_swapped = None
        if acquired:
            with store._lock:
                not_swapped = store._entries[entry.session_key] is entry
        release = authority.bindings.release
        release.set()
        t.join(5.0)

        assert not t.is_alive(), "reset_session never finished after release"
        assert failures == []
        assert acquired, (
            f"reset_local_session held _lock across a parked bindings write "
            f"(probe blocked {held_for:.3f}s)")
        assert not_swapped is True, "child route was published before the txn committed"
        assert result["entry"] is not None
        with store._lock:
            assert store._entries[entry.session_key] is result["entry"]

    def test_newer_full_save_during_the_gate_does_not_swallow_the_marker(
            self, tmp_path, monkeypatch):
        """Convergence: if a NEWER full snapshot is allocated while the gate
        write is in flight (its data cannot contain a marker not yet
        published), the post-publish refresh must re-persist the live entry —
        the DB ends with the published token, not with the stale full
        snapshot."""
        store = _make_store(tmp_path, monkeypatch)
        entry = store.get_or_create_session(_source("fast-refresh"))
        key = entry.session_key
        entered, release = _block_first_fast_upsert(store, monkeypatch)
        failures: list[str] = []
        published: dict = {}

        def _worker():
            try:
                published["token"] = store.mark_turn_active(key)
            except Exception as exc:  # reported via failures
                failures.append(f"worker raised {exc!r}")

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        assert entered.wait(5.0), "fast-path UPSERT never ran"
        acquired, held_for = _probe_lock(store)
        if not acquired:
            release.set()
            t.join(5.0)
            pytest.fail(
                f"fast path held _lock across a parked UPSERT (probe blocked {held_for:.3f}s)")
        # Another writer persists a newer whole-index snapshot while the gate
        # is parked (it queues behind the fast save on _save_lock, which is
        # exactly the serialization the stale-write guards must survive). Its
        # memory snapshot has no marker yet.
        full_done = threading.Event()

        def _full_writer():
            try:
                store._save_entries()
            except Exception as exc:  # reported via failures
                failures.append(f"full writer raised {exc!r}")
            full_done.set()

        t2 = threading.Thread(target=_full_writer, daemon=True)
        t2.start()
        # let the full writer block behind the parked gate
        time.sleep(0.2)  # health: allow HX013 -- widens the race window only; the writer's stale snapshot comes from _save_lock ordering, not this delay
        release.set()
        t.join(5.0)
        t2.join(5.0)

        assert full_done.is_set(), "concurrent full save never finished"
        assert not t.is_alive() and failures == []
        token = published["token"]
        assert token
        row = store._routing_persistence.routing.load_routing_entries(
            routing_scope=store._routing_scope())[key]
        assert json.loads(row)["active_turn_token"] == token
