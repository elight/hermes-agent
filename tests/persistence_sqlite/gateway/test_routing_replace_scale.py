"""A whole-index routing save at production scale stays a fixed handful of statements.

Not a perf suite — a regression guard. The production index is ~12k routes; the pre-delta save deleted and
re-inserted every row inside the store's single writer mutex, and with CPU-bound sibling threads (sqlite3
releases the GIL per step) one save held the mutex 22-64 s and starved every writer behind it (#167938).
The delta save serialises its payload up front and runs per 5,000 routes one retirement read, one upsert
and one delete, so its cost cannot grow per-row inside the transaction. This test pins that the whole-index
save at 10k routes with a one-entry change finishes well inside any patience budget on an idle box: the
base shape measured ~0.12-0.27 s here, so 5 s is a ~20x generosity margin (>= 2 s per the timing-flake
policy) that only a catastrophic re-growth trips.
"""

from __future__ import annotations

import json
import time

BOUNDS_S = 5.0


def _entry(session_id: str) -> str:
    return json.dumps({"session_id": session_id})


def test_a_whole_index_save_at_ten_k_routes_bounded_wall_clock(backend, scope_a):
    store = backend.open(scope_a)
    seed = {f"agent:main:cron:job:{i}": _entry(f"s{i}") for i in range(10_000)}
    store.routing.replace_routing_entries(seed, routing_scope="work")

    wanted = dict(seed)
    changed = "agent:main:cron:job:7"
    added = "agent:main:telegram:room:new"
    removed = "agent:main:cron:job:9"
    del wanted[removed]
    wanted[changed] = _entry("s7-moved")
    wanted[added] = _entry("snew")

    started = time.perf_counter()
    assert store.routing.replace_routing_entries(wanted, routing_scope="work") == set()
    elapsed = time.perf_counter() - started

    rows = store.holder()._read_all(
        "SELECT session_key, entry_json FROM gateway_routing WHERE scope = ?", ("work",))
    assert {row["session_key"]: row["entry_json"] for row in rows} == wanted
    assert elapsed < BOUNDS_S, f"whole-index save of 10k routes took {elapsed:.3f}s"
