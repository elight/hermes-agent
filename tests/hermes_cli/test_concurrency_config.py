"""Unit tests for the ``concurrency:`` config block derivation.

One operator intent (``concurrency.budget``), three derived caps, each still
enforced at its own point. These tests pin the derivation and precedence
rules documented in hermes_cli/concurrency_config.py:

  block sub-key > concurrency.budget (x SESSION_SURFACE_MULTIPLIER for
  sessions) > None (caller falls back to its legacy keys/env/default).

Malformed input must always fall through as if the block were absent.
"""
from __future__ import annotations

import logging

from hermes_cli.concurrency_config import (
    SESSION_SURFACE_MULTIPLIER,
    derive_max_concurrent_children,
    derive_max_concurrent_sessions,
    derive_max_in_progress,
)


# ── max_in_progress (kanban dispatcher) ─────────────────────────────────────

def test_no_block_returns_none():
    assert derive_max_in_progress({}) is None
    assert derive_max_in_progress({"kanban": {"max_in_progress": 3}}) is None


def test_budget_feeds_max_in_progress_one_to_one():
    assert derive_max_in_progress({"concurrency": {"budget": 4}}) == 4


def test_subkey_beats_budget():
    cfg = {"concurrency": {"budget": 4, "max_in_progress": 9}}
    assert derive_max_in_progress(cfg) == 9


def test_string_value_coerced():
    assert derive_max_in_progress({"concurrency": {"budget": " 7 "}}) == 7


def test_invalid_values_fall_through_and_warn(caplog):
    for bad in (0, -3, True, "banana", 2.5, None):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert derive_max_in_progress({"concurrency": {"budget": bad}}) is None
        # An explicit null is silently "absent" (parity with the legacy
        # coercion); everything else malformed logs a warning naming the key.
        if bad is not None:
            assert "concurrency.budget" in caplog.text


def test_non_dict_section_treated_as_absent():
    assert derive_max_in_progress({"concurrency": 5}) is None
    assert derive_max_in_progress({"concurrency": None}) is None
    assert derive_max_in_progress("not a dict") is None
    assert derive_max_in_progress(None) is None


# ── max_concurrent_children (delegation) ────────────────────────────────────

def test_children_follow_budget():
    cfg = {"concurrency": {"budget": 3}}
    assert derive_max_concurrent_children(cfg) == 3


def test_children_subkey_beats_budget():
    cfg = {"concurrency": {"budget": 3, "max_concurrent_children": 8}}
    assert derive_max_concurrent_children(cfg) == 8


def test_children_absent_block_is_none():
    assert derive_max_concurrent_children({}) is None
    assert derive_max_concurrent_children(
        {"delegation": {"max_concurrent_children": 12}}
    ) is None


# ── max_concurrent_sessions (chat surfaces) ─────────────────────────────────
# Returns (cap, explicit): explicit=True means the block decides the outcome
# (cap None = operator disabled the cap), explicit=False means fall through
# to the legacy top-level / gateway.* keys.

def test_sessions_absent_block_falls_through():
    assert derive_max_concurrent_sessions({}) == (None, False)
    assert derive_max_concurrent_sessions(
        {"max_concurrent_sessions": 5}
    ) == (None, False)


def test_sessions_budget_multiplied():
    cap, explicit = derive_max_concurrent_sessions({"concurrency": {"budget": 4}})
    assert explicit is True
    assert cap == 4 * SESSION_SURFACE_MULTIPLIER


def test_sessions_subkey_beats_budget():
    cfg = {"concurrency": {"budget": 4, "max_concurrent_sessions": 12}}
    assert derive_max_concurrent_sessions(cfg) == (12, True)


def test_sessions_zero_explicitly_disables():
    # Legacy semantics: 0/null = unlimited. Inside the block that is an
    # EXPLICIT disable and must not fall through to the budget multiplier.
    cfg = {"concurrency": {"budget": 4, "max_concurrent_sessions": 0}}
    assert derive_max_concurrent_sessions(cfg) == (None, True)


def test_sessions_invalid_subkey_falls_to_budget():
    cfg = {"concurrency": {"budget": 2, "max_concurrent_sessions": "banana"}}
    cap, explicit = derive_max_concurrent_sessions(cfg)
    assert explicit is True
    assert cap == 2 * SESSION_SURFACE_MULTIPLIER


def test_sessions_invalid_budget_not_explicit():
    # An invalid budget is "as if absent": legacy keys still decide.
    assert derive_max_concurrent_sessions({"concurrency": {"budget": -1}}) == (None, False)
