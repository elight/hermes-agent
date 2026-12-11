"""Regression tests for the /api/profiles/sessions stale-while-revalidate scan cache.

The route fans out every profile's state.db per request; the fleet's stores are
multi-GB and the fan-out re-scan is what pinned this op at the histogram ceiling
while the worker pool convoyed (perf card 8989). The cache must:
- serve identical in-TTL calls from one shared scan,
- coalesce concurrent cold misses (singleflight),
- on expiry, serve the previous payload IMMEDIATELY and refresh in the background,
- spawn exactly one background refresh per key, serialized against all other scans,
- drop (never retain) payloads carrying profile errors, so a recovered store
  shows on the next poll instead of staying an empty page for the TTL,
- keep the FastAPI signature intact.
"""

import inspect
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from hermes_cli.web_routers import profiles


class SessionsListCacheTests(unittest.TestCase):
    def setUp(self):
        profiles._profiles_sessions_list_cache_clear()
        self.addCleanup(profiles._profiles_sessions_list_cache_clear)

    # ── reuse basics (mirrors of the sidebar cache doctrine) ────────────────

    def test_identical_call_within_ttl_scans_once_and_returns_copies(self):
        calls = 0

        @profiles._stale_revalidate_cache
        def scan(profile="all", limit=20):
            nonlocal calls
            calls += 1
            return {"profile": profile, "sessions": [{"limit": limit}]}

        first = scan()
        first["sessions"][0]["limit"] = 999
        second = scan(profile="all", limit=20)

        self.assertEqual(calls, 1)
        self.assertEqual(second, {"profile": "all", "sessions": [{"limit": 20}]})

    def test_coalesces_concurrent_cold_scans(self):
        workers = 12
        entered = threading.Event()
        release = threading.Event()
        calls = 0
        calls_lock = threading.Lock()

        @profiles._stale_revalidate_cache
        def scan(profile="all"):
            nonlocal calls
            with calls_lock:
                calls += 1
            entered.set()
            self.assertTrue(release.wait(timeout=2))
            return {"profile": profile, "sessions": []}

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(scan, "default") for _ in range(workers)]
            self.assertTrue(entered.wait(timeout=1))
            time.sleep(0.05)  # health: allow HX013 -- settle window so waiters pile onto the singleflight; assertions are event-driven
            release.set()
            results = [future.result(timeout=2) for future in futures]

        self.assertEqual(calls, 1)
        self.assertEqual(results, [{"profile": "default", "sessions": []}] * workers)

    def test_ttl_zero_disables_the_cache(self):
        calls = 0

        @profiles._stale_revalidate_cache
        def scan():
            nonlocal calls
            calls += 1
            return {"generation": calls}

        with mock.patch.object(profiles, "_LIST_CACHE_TTL_SECONDS", 0.0):
            self.assertEqual((scan(), scan()), ({"generation": 1}, {"generation": 2}))

    def test_preserves_fastapi_signature(self):
        def scan(profile: str = "all", limit: int = 20):
            return profile, limit

        wrapped = profiles._stale_revalidate_cache(scan)

        self.assertEqual(inspect.signature(wrapped), inspect.signature(scan))

    def test_cache_is_bounded(self):
        with mock.patch.object(profiles, "_LIST_CACHE_MAX_ENTRIES", 2):
            @profiles._stale_revalidate_cache
            def scan(key):
                return {"key": key}

            for index in range(3):
                scan(index)
            self.assertEqual(len(profiles._LIST_CACHE), 2)

    # ── stale-while-revalidate core ─────────────────────────────────────────

    def test_expiry_serves_stale_immediately_and_refreshes_in_background(self):
        done = threading.Event()
        started = threading.Event()

        @profiles._stale_revalidate_cache
        def scan():
            if scan.calls:  # background refresh: hold the scan open
                started.set()
                self.assertTrue(done.wait(timeout=2))
            scan.calls += 1
            return {"generation": scan.calls}
        scan.calls = 0

        clock = [100.0]
        with mock.patch.object(profiles.time, "monotonic", side_effect=lambda: clock[0]):
            self.assertEqual(scan(), {"generation": 1})   # cold: synchronous
            clock[0] = 106.0                              # TTL expired
            self.assertEqual(scan(), {"generation": 1})   # stale served instantly
            self.assertTrue(started.wait(timeout=1))      # refresher is running
            self.assertEqual(scan(), {"generation": 1})   # still non-blocking
            done.set()

        deadline = time.time() + 2
        converged = False
        while time.time() < deadline and not converged:
            with profiles._LIST_CACHE_LOCK:
                values = [entry[1] for entry in profiles._LIST_CACHE.values()]
            converged = any(value.get("generation") == 2 for value in values)
            if not converged:
                time.sleep(0.01)
        self.assertTrue(converged, "background refresh never published generation 2")

    def test_expired_callers_spawn_exactly_one_background_refresh(self):
        release = threading.Event()
        scan_started = threading.Event()
        scans = 0
        scans_lock = threading.Lock()

        @profiles._stale_revalidate_cache
        def scan():
            nonlocal scans
            with scans_lock:
                scans += 1
                hold = scans == 2  # hold the BACKGROUND refresh open, not the cold scan
            if hold:
                scan_started.set()
                self.assertTrue(release.wait(timeout=2))
            return {"generation": scans}

        clock = [100.0]
        with mock.patch.object(profiles.time, "monotonic", side_effect=lambda: clock[0]):
            scan()                                        # cold (scan #1)
            clock[0] = 106.0
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(scan) for _ in range(8)]
                self.assertTrue(scan_started.wait(timeout=1))
                time.sleep(0.05)  # health: allow HX013 -- settle window so all eight callers read the in-flight flag before the refresh completes
                release.set()
                results = [future.result(timeout=2) for future in futures]
            for response in results:
                self.assertEqual(response["generation"], 1)   # all served stale

        deadline = time.time() + 2
        while time.time() < deadline:
            with scans_lock:
                saw_refresh = scans >= 2
            if saw_refresh:
                break
            time.sleep(0.01)
        with scans_lock:
            self.assertEqual(scans, 2, f"expected exactly one background refresh, saw {scans}")

    def test_cold_miss_survives_while_background_refresh_holds_the_lock(self):
        # A different key's background refresh must not wedge a NEW key's cold
        # miss forever — the miss waits at most the one in-flight scan.
        release = threading.Event()
        started = threading.Event()
        slow_scans = 0

        @profiles._stale_revalidate_cache
        def scan(key):
            nonlocal slow_scans
            if key == "slow":
                slow_scans += 1
                if slow_scans >= 2:  # only the background refresh blocks
                    started.set()
                    self.assertTrue(release.wait(timeout=2))
                return {"key": key}
            return {"key": key}

        clock = [100.0]
        with mock.patch.object(profiles.time, "monotonic", side_effect=lambda: clock[0]):
            scan("slow")                                  # cold #1
            clock[0] = 106.0
            scan("slow")                                  # stale, spawns refresh
            self.assertTrue(started.wait(timeout=1))
            clock[0] = 106.1
            cold = None
            other_done = threading.Event()

            def _other():
                nonlocal cold
                cold = scan("other")                      # cold miss, waits on lock
                other_done.set()

            thread = threading.Thread(target=_other, daemon=True)
            thread.start()
            time.sleep(0.1)  # health: allow HX013 -- settle window for the cold miss to park on the scan lock; release/finish assertions are event-driven
            release.set()                                 # refresher finishes
            self.assertTrue(other_done.wait(timeout=2))   # cold miss completes
            self.assertEqual(cold, {"key": "other"})

    # ── error doctrine (mirrors sidebar) ───────────────────────────────────

    def test_error_payload_is_not_retained(self):
        calls = 0

        @profiles._stale_revalidate_cache
        def scan():
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"errors": [{"profile": "default", "error": "disk I/O error"}],
                        "sessions": []}
            return {"errors": [], "sessions": [{"id": "ok"}]}

        first = scan()
        second = scan()
        self.assertEqual(first["errors"][0]["error"], "disk I/O error")
        self.assertEqual(second["sessions"], [{"id": "ok"}])
        self.assertEqual(calls, 2)

    def test_raising_cold_scan_is_not_retained(self):
        calls = 0

        @profiles._stale_revalidate_cache
        def scan():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient")
            return {"ok": True}

        with self.assertRaisesRegex(RuntimeError, "transient"):
            scan()
        self.assertEqual(scan(), {"ok": True})
        self.assertEqual(calls, 2)

    def test_failed_background_refresh_drops_the_stale_entry(self):
        # Serving a stale-but-healthy page after the store STARTED failing would
        # hide the failure; the next caller must scan fresh and see the errors.
        release = threading.Event()
        started = threading.Event()

        @profiles._stale_revalidate_cache
        def scan():
            if scan.calls:
                started.set()
                self.assertTrue(release.wait(timeout=2))
                raise RuntimeError("store went away")
            scan.calls += 1
            return {"sessions": [{"id": "healthy"}]}
        scan.calls = 0

        clock = [100.0]
        with mock.patch.object(profiles.time, "monotonic", side_effect=lambda: clock[0]):
            scan()                                        # cold healthy
            clock[0] = 106.0
            stale = scan()                                # serves healthy stale
            self.assertEqual(stale["sessions"], [{"id": "healthy"}])
            self.assertTrue(started.wait(timeout=1))
            release.set()

        deadline = time.time() + 2
        emptied = False
        while time.time() < deadline and not emptied:
            with profiles._LIST_CACHE_LOCK:
                emptied = not profiles._LIST_CACHE
            if not emptied:
                time.sleep(0.01)
        self.assertTrue(emptied, "failed background refresh must drop the stale entry")


def _route_fakes(rows_by_profile, fanout_counter):
    """Seams for get_profiles_sessions: per-profile scan shapes the route consumes."""

    class FakeStore:
        def __init__(self, rows):
            self._count = len(rows)
            self.sessions = mock.Mock()
            self.sessions.count_sessions.return_value = self._count

    def read_profile_db(name, home, errors, fn):
        fanout_counter.append(name)
        store = FakeStore(rows_by_profile.get(name, []))
        rows = [dict(row) for row in rows_by_profile.get(name, [])]
        with mock.patch.object(profiles, "_session_rows", return_value=rows):
            fn(store)

    return read_profile_db


class RouteLevelCacheTests(unittest.TestCase):
    """The real route function, module seams patched: polls inside the TTL share
    one fan-out; a different page shape is a different key."""

    def setUp(self):
        profiles._profiles_sessions_list_cache_clear()
        self.addCleanup(profiles._profiles_sessions_list_cache_clear)

    def _call(self, **overrides):
        args = dict(limit=200, offset=0, min_messages=0, archived="exclude", order="recent",
                    profile="all", source=None, sources=None, exclude_sources=None, full=False)
        args.update(overrides)
        return profiles.get_profiles_sessions(**args)

    def test_polls_within_ttl_share_one_fanout(self):
        rows = {"default": [{"id": "s1", "source": "cli", "started_at": 1.0, "last_active": 2.0}],
                "ops": [{"id": "s2", "source": "cli", "started_at": 1.0, "last_active": 3.0}]}
        fanout = []
        with mock.patch.object(profiles, "_profile_targets",
                               return_value=[("default", "/p/default"), ("ops", "/p/ops")]), \
             mock.patch.object(profiles, "_read_profile_db",
                               side_effect=_route_fakes(rows, fanout)), \
             mock.patch.object(profiles, "_corrupt_profile_stores", return_value={}), \
             mock.patch.object(profiles, "subagent_listing_scope", return_value=(False, None)):
            first = self._call()
            second = self._call()

        self.assertEqual([name for name in fanout if name == "default"], ["default"],
                         "in-TTL polls must share one 15-profile fan-out")
        self.assertEqual(first, second)
        self.assertEqual([s["id"] for s in first["sessions"]], ["s2", "s1"])
        self.assertEqual(first["profile_totals"], {"default": 1, "ops": 1})
        self.assertEqual(first["total"], 2)

    def test_different_page_shape_ignores_the_cache(self):
        rows = {"default": [{"id": f"s{n}", "source": "cli", "started_at": float(n),
                             "last_active": float(n)} for n in range(3)]}
        fanout = []
        with mock.patch.object(profiles, "_profile_targets", return_value=[("default", "/p/default")]), \
             mock.patch.object(profiles, "_read_profile_db", side_effect=_route_fakes(rows, fanout)), \
             mock.patch.object(profiles, "_corrupt_profile_stores", return_value={}), \
             mock.patch.object(profiles, "subagent_listing_scope", return_value=(False, None)):
            page0 = self._call(limit=2, offset=0)
            page1 = self._call(limit=2, offset=2)

        self.assertEqual(len([name for name in fanout if name == "default"]), 2)
        self.assertEqual([s["id"] for s in page0["sessions"]], ["s2", "s1"])
        self.assertEqual([s["id"] for s in page1["sessions"]], ["s0"])


if __name__ == "__main__":
    unittest.main()
