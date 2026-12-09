"""Regression: cap=1 must never let one assignee claim two slots.

Filed from t_69607cbc (island-of-misfit-cards, 2026-12-03): the gateway
dispatcher spawned ``spawned=2`` in ONE tick for two ready @ops tasks under
``max_in_progress_per_profile=1`` (claimed 09:12:04/09:12:05, lock
hermes:485755, runs 3485/3486), and an earlier pair claimed 80 s apart while
the first row was still ``running`` (t_c58d564d 07:55:48 + t_096a9fec
07:57:08). A third shape: 4 principal-engineer claims in the first tick after
boot (06:28:58-06:29:03). This file pins all three shapes:

* same-tick: N ready rows, one assignee, cap=1 -> exactly one claim.
* across consecutive ticks: the first row still ``running`` -> no second claim.
* the gateway dispatcher class (not just dispatch_once) with the boot-resolved
  settings object, which is the real production entry point.
"""
from __future__ import annotations

import os
import sys
import tempfile

import pytest


def _purged_module_names():
    """Names in sys.modules this fixture deliberately purges + re-imports."""
    return [
        name for name in sys.modules
        if name.startswith("hermes_cli")
        or name.startswith("hermes_state")
        or name == "hermes_constants"
    ]


@pytest.fixture()
def isolated_kanban_home_with_profiles(monkeypatch):
    """Fresh HERMES_HOME with kanban DB + alpha/beta/default profiles.

    The purge + re-import is deliberate: the test body needs a hermes_cli
    module set bound to the temp home. But teardown MUST restore the snapshot
    — every later test file in this process that bound hermes_cli names at
    import time holds references to the originals, and without a restore it
    patches stale twins while late-bound imports resolve to the fresh ones
    (split module identity / split singletons; t_aa8a546e reddened three
    test_kanban_review_fanout_dispatch.py cases with FakePopen.calls == 0).
    """
    test_home = tempfile.mkdtemp(prefix="kanban_cap_leak_test_")
    for prof in ("alpha", "beta", "default"):
        os.makedirs(os.path.join(test_home, "profiles", prof), exist_ok=True)
        with open(os.path.join(test_home, "profiles", prof, "config.yaml"), "w") as fh:
            fh.write("{}\n")
    monkeypatch.setenv("HERMES_HOME", test_home)
    saved = {name: sys.modules[name] for name in _purged_module_names()}
    for name in saved:
        del sys.modules[name]
    try:
        from hermes_cli import kanban_db
        from hermes_cli import kanban_db_dispatch
        monkeypatch.setattr(kanban_db_dispatch, "_system_memory_sample", dict)
        yield kanban_db
    finally:
        # Drop the fresh twins AND anything lazily imported under these
        # names during the test before restoring, so no fresh/original mix
        # can survive into later files (they would re-import cleanly).
        for name in _purged_module_names():
            del sys.modules[name]
        sys.modules.update(saved)


def _fake_spawn(*args, **kwargs):
    return 12345


def test_same_tick_four_ready_one_assignee_cap_one(isolated_kanban_home_with_profiles):
    """One tick, four ready rows for 'alpha', cap=1 -> exactly one claim."""
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        for i in range(4):
            kb.create_task(conn, title=f"leak-{i}", assignee="alpha")
    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=False,
            max_in_progress_per_profile=1,
        )
    alpha_spawns = [s for s in res.spawned if s[1] == "alpha"]
    assert len(alpha_spawns) == 1, f"cap=1 leaked {len(alpha_spawns)} claims in one tick"
    assert len(res.skipped_per_profile_capped) == 3


def test_consecutive_ticks_first_row_still_running(isolated_kanban_home_with_profiles):
    """Two ticks, first row never completes -> the second tick claims nothing.

    Mirrors t_c58d564d + t_096a9fec: tick A claims task 1 (row goes
    'running'); tick B re-queries the DB count and must see alpha=1 there.
    """
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        for i in range(2):
            kb.create_task(conn, title=f"across-{i}", assignee="alpha")
    with kbc.connect_closing() as conn:
        res1 = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=False,
            max_in_progress_per_profile=1,
        )
    assert len(res1.spawned) == 1
    # Tick B: nothing completed in between — the running row must hold the slot.
    with kbc.connect_closing() as conn:
        res2 = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=False,
            max_in_progress_per_profile=1,
        )
    assert res2.spawned == [], f"second tick claimed while first row still running: {res2.spawned}"
    assert len(res2.skipped_per_profile_capped) == 1


def test_gateway_dispatcher_class_single_tick(isolated_kanban_home_with_profiles, monkeypatch):
    """The production entry point: _KanbanDispatcher.tick_once with settings
    as resolved at boot (cap=1, max_in_progress=8, default_assignee set).

    Mirrors the 09:12:05,734 log line '[island-of-misfit-cards]: spawned=2'
    — two @ops ready tasks, one tick, two spawns.
    """
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        for i in range(2):
            kb.create_task(conn, title=f"prod-{i}", assignee="alpha")

    from gateway import kanban_watchers_dispatcher as kwd

    captured: list[dict] = []

    class _RecordingDispatch:
        """Stands in for the kanban_db_dispatch module inside the gateway tick."""

        def __getattr__(self, name):
            return getattr(kbd, name)

        def dispatch_once(self, conn, *, board=None, **kwargs):
            captured.append({"board": board, **kwargs})
            return kbd.dispatch_once(
                conn, board=board, spawn_fn=_fake_spawn, **kwargs,
            )

    monkeypatch.setattr(kwd, "_kbd", _RecordingDispatch)

    settings = kwd._DispatcherSettings(
        interval=60.0,
        max_spawn=None,
        max_in_progress=8,
        failure_limit=kbd.DEFAULT_FAILURE_LIMIT,
        stale_timeout_seconds=0,
        reconcile_orphans=True,
        default_assignee="default",
        max_in_progress_per_profile=1,
    )
    disp = kwd._KanbanDispatcher(kb, settings)
    results = disp.tick_once()
    spawned = [s for _slug, r in results if r is not None for s in r.spawned]
    assert len(spawned) == 1, f"gateway tick spawned {len(spawned)} for one capped assignee"
    # The kwargs that reach the per-board dispatch must actually carry the cap.
    assert captured, "board dispatch fn was never called"
    for kwargs in captured:
        assert kwargs.get("max_in_progress_per_profile") == 1, (
            f"cap lost before reaching dispatch_once: {sorted(kwargs)}"
        )


def test_cap_override_plugin_path_spawns_two_and_reports(
        isolated_kanban_home_with_profiles, monkeypatch):
    """The production signature, explained — NOT a core leak.

    The double-claims this card was filed against (t_28c70f15 + t_8b60d402,
    both @ops, claimed 09:12:04/09:12:05, lock hermes:485755, boot cap=1) came
    from the kanban-one-card plugin wrapping _dispatch_lane_task: it counts
    RUNNING across ALL boards and rewrites kwargs["per_profile_cap"] to the
    profile's own kanban.max_in_flight_per_profile (ops: 2). Under the
    effective cap of 2 the same-tick double spawn was legal; only the boot
    line lied. This pins both halves: the override path spawns 2, and the
    tick REPORTS the override via cap_overrides so the stuck warning names it.
    """
    kb = isolated_kanban_home_with_profiles
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_db_dispatch.suppression import describe_suppression

    with kbc.connect_closing() as conn:
        kb.create_board(slug="default", name="Test")
        for i in range(2):
            kb.create_task(conn, title=f"override-{i}", assignee="alpha")

    orig = kbd._dispatch_lane_task

    def plugin_like(conn, row, assignee, result, *args, **kwargs):
        # Replica of the plugin's rewrite: effective cap 2 for alpha.
        if assignee == "alpha" and isinstance(kwargs.get("per_profile_running"), dict):
            kwargs["per_profile_cap"] = 2
        return orig(conn, row, assignee, result, *args, **kwargs)

    monkeypatch.setattr(kbd, "_dispatch_lane_task", plugin_like)
    with kbc.connect_closing() as conn:
        res = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn, dry_run=False,
            max_in_progress_per_profile=1,
        )
    alpha = [s for s in res.spawned if s[1] == "alpha"]
    assert len(alpha) == 2, (
        f"plugin-style override should allow 2 claims, got {res.spawned}")
    assert res.cap_overrides == [("alpha", 1, 2)], (
        "the effective cap must be reported against the configured cap "
        f"(t_69607cbc), got {res.cap_overrides}")
    assert "cap_overridden=alpha:1->2" in describe_suppression([res])
