"""Gateway dispatcher settings resolution: the ``concurrency:`` block feeds
``max_in_progress`` at the boot resolution, with the legacy ``kanban.*`` key
as fallback (card t_80b1723d precedence rule: anything inside the block beats
anything outside it; a malformed block changes nothing).
"""
from __future__ import annotations

from types import SimpleNamespace

from gateway.kanban_watchers_dispatcher import _resolve_dispatcher_settings

_KB = SimpleNamespace(DEFAULT_FAILURE_LIMIT=2)


def _settings(kanban_cfg, full_cfg):
    return _resolve_dispatcher_settings(kanban_cfg, _KB, full_cfg)


def test_concurrency_subkey_beats_kanban_max_in_progress():
    s = _settings({"max_in_progress": 3},
                  {"concurrency": {"budget": 9, "max_in_progress": 7}})
    assert s.max_in_progress == 7


def test_concurrency_budget_feeds_dispatcher_cap():
    s = _settings({"max_in_progress": 3}, {"concurrency": {"budget": 2}})
    assert s.max_in_progress == 2


def test_absent_block_keeps_legacy_semantics():
    s = _settings({"max_in_progress": 3}, {"concurrency": {}})
    assert s.max_in_progress == 3
    s = _settings({"max_in_progress": 3}, None)
    assert s.max_in_progress == 3


def test_malformed_block_falls_through():
    s = _settings({"max_in_progress": 3},
                  {"concurrency": {"budget": "banana", "max_in_progress": 0}})
    assert s.max_in_progress == 3


def test_block_does_not_disturb_other_settings():
    s = _settings({"max_spawn": 5, "max_in_progress": 3,
                   "max_in_progress_per_profile": 2},
                  {"concurrency": {"budget": 1}})
    assert s.max_in_progress == 1
    assert s.max_spawn == 5
    assert s.max_in_progress_per_profile == 2
