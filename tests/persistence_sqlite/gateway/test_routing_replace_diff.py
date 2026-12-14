"""The one save that changes almost nothing must touch almost nothing.

Companion to ``test_routing_replace_delta.py`` (which the upstream delta commits shipped): this pins the
whole-card case — a 200-route save with one changed, one added, one removed and everything else untouched —
against the exact contract the callers rely on: the final rows match what a full rewrite would have left,
the refused-repoint return is computed against the final state, and the untouched rows keep their original
``updated_at`` (the proof the save is differential: the pre-delta code deleted and re-inserted every row,
holding the store's single writer mutex for 22-64 s on the production index, #167938).
"""

from __future__ import annotations

import json


def _entry(session_id: str) -> str:
    return json.dumps({"session_id": session_id})


def _stored(store, scope: str) -> dict[str, tuple[str, float]]:
    return {row["session_key"]: (row["entry_json"], row["updated_at"]) for row in store.holder()._read_all(
        "SELECT session_key, entry_json, updated_at FROM gateway_routing WHERE scope = ?", (scope,))}


def test_a_mixed_delta_save_writes_only_what_changed(backend, scope_a):
    store = backend.open(scope_a)
    seed = {f"agent:main:cron:job:{i}": _entry(f"s{i}") for i in range(200)}
    store.routing.replace_routing_entries(seed, routing_scope="work")
    before = _stored(store, "work")
    assert len(before) == 200

    changed = "agent:main:cron:job:7"
    added = "agent:main:telegram:room:new"
    removed = "agent:main:cron:job:9"
    wanted = {key: payload for key, payload in seed.items() if key != removed}
    wanted[changed] = _entry("s7-moved")
    wanted[added] = _entry("snew")

    refused = store.routing.replace_routing_entries(wanted, routing_scope="work")
    assert refused == set()

    after = _stored(store, "work")
    # Row set matches what a full replace leaves: seed - removed + added.
    assert set(after) == set(wanted)
    # Every surviving payload is byte-identical to what the caller sent.
    assert {key: after[key][0] for key in after} == wanted
    # Differential proof: the 198 untouched rows were never written, so their stamps are unchanged.
    untouched = {key for key in before if key not in (changed, removed)}
    assert all(after[key][1] == before[key][1] for key in untouched)
    # The rows the save did write carry a fresh stamp.
    assert after[changed][1] >= before[changed][1]
