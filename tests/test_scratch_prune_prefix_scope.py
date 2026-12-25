"""``prune_idle_entries(..., only_prefixes=...)``: the suite scratch root is shared.

The suite writes ``r-*`` (per-attempt) and ``b-*`` (routed session basetemp) entries into a
root that foreign tooling also populates (``pytest-of-*``, compile caches, other
tools' directories). A mis-scaled idle bound must never be able to reach a foreign
directory, so the caller names the prefixes it owns; anything else is invisible to
that pass — not "kept with a log line", never listed for deletion at all.
"""

import os
import time

import pytest

import hermes_constants_scratch as scratch

pytestmark = pytest.mark.platforms("posix")

OLD = time.time() - 48 * 3600


def _aged_dir(root, name):
    entry = root / name
    (entry / "inner").mkdir(parents=True)
    (entry / "inner" / "blob").write_text("x", encoding="utf-8")
    for path in [entry, entry / "inner", entry / "inner" / "blob"]:
        os.utime(path, (OLD, OLD))
    return entry


def test_only_prefixed_idle_entries_are_removed(tmp_path):
    for name in ("r-dead", "b-dead", "g-gardening", "pytest-of-someone", "node-cache"):
        _aged_dir(tmp_path, name)

    removed = scratch.prune_idle_entries(
        tmp_path, 24.0, frozenset(), only_prefixes=frozenset({"r-", "b-"}))

    assert removed == 2
    assert not (tmp_path / "r-dead").exists() and not (tmp_path / "b-dead").exists()
    for foreign in ("g-gardening", "pytest-of-someone", "node-cache"):
        assert (tmp_path / foreign).is_dir()


def test_without_the_filter_everything_idle_is_still_pruned(tmp_path):
    # The default (no filter) is byte-for-byte the old behaviour: Hermes' own scratch
    # dir has no foreign tenants and its full retention sweep must not narrow.
    _aged_dir(tmp_path, "anything-at-all")
    removed = scratch.prune_idle_entries(tmp_path, 24.0, frozenset())
    assert removed == 1
    assert not (tmp_path / "anything-at-all").exists()


def test_a_live_prefixed_entry_survives_the_filtered_pass(tmp_path):
    entry = _aged_dir(tmp_path, "r-old")
    (entry / "fresh").write_text("touched again")  # subtree write after the cutoff
    removed = scratch.prune_idle_entries(
        tmp_path, 24.0, frozenset(), only_prefixes=frozenset({"r-"}))
    assert removed == 0
    assert entry.is_dir()
