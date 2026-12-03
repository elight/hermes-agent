"""Tests for the ``kanban_dispatch_limits`` directive hook.

A plugin-supplied resolver for the dispatcher's own caps: fired by
``dispatch_once`` once per board per tick, BEFORE the board's single-writer
dispatch lock is acquired, so a slow resolver never extends the critical
section (the #64231 rule the ``on_kanban_dispatch_tick`` re-port established
for the observer side). Dict results apply field-by-field in registration
order, last-writer-wins per key (the ``pre_transcription`` idiom); accepted
fields are ``max_spawn``, ``max_in_progress`` and
``max_in_progress_per_profile``, each a positive int. Everything else —
no hook registered, an empty/None/invalid return, a raising callback —
falls back to the configured/derived caps, unchanged (fail-open: the
dispatcher must never lose its cap because a plugin misbehaved).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.plugins import get_plugin_manager


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_spawn_factory(spawns: list):
    def _spawn(task, workspace, **kwargs):
        spawns.append(task.id)
        return 4242
    return _spawn


@pytest.fixture
def limit_hook(monkeypatch):
    """Register one callback for ``kanban_dispatch_limits``; returns a setter.

    The setter installs the callback (a callable or a dict coerced to one)
    and returns the list of kwargs dicts the callback received.
    """
    mgr = get_plugin_manager()
    saved = {k: list(v) for k, v in mgr._hooks.items()}
    received: list[dict] = []

    def _install(callback):
        if isinstance(callback, dict):
            payload = callback
            callback = lambda **kw: (received.append(kw), payload)[1]
        mgr._hooks.setdefault("kanban_dispatch_limits", []).append(callback)

    try:
        yield _install, received
    finally:
        mgr._hooks = saved


def _two_ready_tasks(conn):
    ids = [kb.create_task(conn, title=f"t{i}", assignee="alice") for i in range(2)]
    return ids


def test_no_hook_registered_caps_are_unchanged(kanban_home, all_assignees_spawnable):
    """Baseline: with no resolver registered, today's cap behavior is intact."""
    spawns: list = []
    with kbc.connect() as conn:
        _two_ready_tasks(conn)
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress=2)
    assert len(spawns) == 2
    assert len(res.spawned) == 2


def test_hook_override_lowers_cap_and_blocks_spawn(
    kanban_home, all_assignees_spawnable, limit_hook,
):
    """max_in_progress=2 with the hook returning 1 → exactly one spawn."""
    install, _ = limit_hook
    install({"max_in_progress": 1})
    spawns: list = []
    with kbc.connect() as conn:
        _two_ready_tasks(conn)
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress=2)
    assert len(spawns) == 1
    assert len(res.spawned) == 1


def test_hook_override_applies_to_max_spawn(kanban_home, all_assignees_spawnable, limit_hook):
    install, _ = limit_hook
    install({"max_spawn": 1})
    spawns: list = []
    with kbc.connect() as conn:
        _two_ready_tasks(conn)
        kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns), max_spawn=5)
    assert len(spawns) == 1


def test_hook_override_applies_to_max_in_progress_per_profile(
    kanban_home, all_assignees_spawnable, limit_hook,
):
    install, _ = limit_hook
    install({"max_in_progress_per_profile": 1})
    spawns: list = []
    with kbc.connect() as conn:
        kb.create_task(conn, title="a1", assignee="alice")
        kb.create_task(conn, title="a2", assignee="alice")
        kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress_per_profile=5,
        )
    assert len(spawns) == 1


def test_hook_raises_fails_open_to_configured_caps(
    kanban_home, all_assignees_spawnable, limit_hook,
):
    def _boom(**kw):
        raise RuntimeError("resolver exploded")

    install, _ = limit_hook
    install(_boom)
    spawns: list = []
    with kbc.connect() as conn:
        _two_ready_tasks(conn)
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress=2)
    assert len(spawns) == 2
    assert len(res.spawned) == 2


def test_invalid_overrides_are_ignored(
    kanban_home, all_assignees_spawnable, limit_hook,
):
    """Only positive ints override: 0, negatives, bools, floats, strings,
    None values and unknown keys all fall through to the configured caps."""
    install, _ = limit_hook
    install({
        "max_in_progress": 0,
        "max_spawn": -3,
        "max_in_progress_per_profile": True,
    })
    install({"max_in_progress": "1", "max_spawn": 1.0})
    install({"max_in_progress": None})
    install({"max_workers": 1, "unknown": 2})
    spawns: list = []
    with kbc.connect() as conn:
        _two_ready_tasks(conn)
        kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress=2)
    assert len(spawns) == 2


def test_non_dict_results_are_ignored(
    kanban_home, all_assignees_spawnable, limit_hook,
):
    """A resolver that answers a list / str / int / None has no fields to
    apply: nothing overrides, and no plumbing error escapes to the tick."""
    install, _ = limit_hook
    for payload in ({}, [], "nope", 5, None):
        install(lambda p=payload, **kw: p)
    spawns: list = []
    with kbc.connect() as conn:
        _two_ready_tasks(conn)
        kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress=2)
    assert len(spawns) == 2


def test_registration_order_last_writer_wins(kanban_home, all_assignees_spawnable, limit_hook):
    """Two resolvers: last registered wins per key."""
    install, _ = limit_hook
    install({"max_in_progress": 1})
    install({"max_in_progress": 2})
    spawns: list = []
    with kbc.connect() as conn:
        _two_ready_tasks(conn)
        kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress=5)
    # First hook lowers to 1, the later hook re-states 2 — the LAST writer wins.
    assert len(spawns) == 2


def test_limit_keys_merge_across_resolvers(kanban_home, all_assignees_spawnable, limit_hook):
    """Different keys from different resolvers both apply; the tighter binds."""
    install, _ = limit_hook
    install({"max_in_progress": 5})
    install({"max_spawn": 1})
    spawns: list = []
    with kbc.connect() as conn:
        _two_ready_tasks(conn)
        kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress=5)
    # max_in_progress=5 (last writer) and max_spawn=1 (only writer) merge;
    # the tighter max_spawn binds.
    assert len(spawns) == 1


def test_hook_receives_configured_caps_and_board_context(
    kanban_home, all_assignees_spawnable, limit_hook,
):
    """Kwargs carry the caps as handed to dispatch_once, plus board/dry_run."""
    install, received = limit_hook
    install({})
    with kbc.connect() as conn:
        kbd.dispatch_once(
            conn, spawn_fn=lambda *a, **k: 1,
            max_spawn=7, max_in_progress=9, max_in_progress_per_profile=3,
            dry_run=True,
        )
    assert received, "hook did not fire"
    kw = received[-1]
    assert kw["max_spawn"] == 7
    assert kw["max_in_progress"] == 9
    assert kw["max_in_progress_per_profile"] == 3
    assert kw["dry_run"] is True


def test_hook_fires_outside_dispatch_lock(kanban_home, limit_hook):
    """Contract (the #64231 rule): the resolver runs BEFORE the single-writer
    lock is taken. From inside the callback the board's dispatch lock must be
    acquirable — flock conflicts across fds within one process, so this fails
    if the hook ever fires inside the critical section."""
    db_path = kb.kanban_db_path()
    acquired: list[bool] = []

    def _probe_lock(**kw):
        with kbc._dispatch_tick_lock(db_path) as held:
            acquired.append(held)

    install, _ = limit_hook
    install(_probe_lock)
    with kbc.connect() as conn:
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)
    assert acquired == [True]


def test_hook_fires_once_per_tick(kanban_home, limit_hook):
    install, received = limit_hook
    install({})
    with kbc.connect() as conn:
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)
    assert len(received) == 1


def test_shell_registration_is_refused_loudly():
    """A shell hook cannot express positive-int limit fields (_parse_response has
    no channel for them — stdout would be silently dropped), so the config parse
    must refuse the registration, not accept an inert hook."""
    from agent import shell_hooks
    from hermes_cli.plugins import SHELL_UNSUPPORTED_HOOKS

    assert "kanban_dispatch_limits" in SHELL_UNSUPPORTED_HOOKS
    assert shell_hooks._parse_hooks_block({
        "kanban_dispatch_limits": [{"command": "/tmp/limits.sh"}],
    }) == []


def test_hook_override_can_raise_cap_above_configured(
    kanban_home, all_assignees_spawnable, limit_hook,
):
    """A resolver may also RAISE the cap (that is the point of a
    VRAM-aware supplier): configured 1, hook says 2 → both spawn."""
    install, _ = limit_hook
    install({"max_in_progress": 2})
    spawns: list = []
    with kbc.connect() as conn:
        _two_ready_tasks(conn)
        kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns), max_in_progress=1)
    assert len(spawns) == 2
