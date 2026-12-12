"""Tests for the Kanban DB layer (hermes_cli.kanban_db).

Package split of the former tests/hermes_cli/test_kanban_db.py monolith so
each topic module stays under the FILE_LINES cap (t_cf477acc, the ratchet's
own remedy: `<stem>.py` -> `<stem>/` package with topic modules). Modules
mirror the section banners of the monolith:

- test_schema_init: schema init, connect-time migration, column healing.
- test_sqlite_fallback: NFS WAL fallback, close-on-failure.
- test_claim_cas: time-delay parking, stale-claim reclaim.
- test_respawn_guard: rate-limit requeue, terminal-provider blocking, respawn guard.
- test_task_lifecycle: recompute_ready, parent-completion invariant, delete/cascade.
- test_workspace_scratch: worktree workspace resolution, scratch-cleanup containment.
- test_shared_board_paths: cross-profile shared-board path resolution (#19348).
- test_dependency_links: link/unlink dependency-wait events.
- test_dispatcher_spawn: _resolve_hermes_argv, pinned worker PYTHONPATH.
- test_dispatch_limit: dispatch_once max_in_progress vs the review column.
- test_corruption_guard: corrupt-DB backup reuse (#30687).
- test_scratch_tip: first-use scratch tip.
- test_write_txn: write_txn exception/header behaviour.
- test_archive_terminate: archive-while-running terminates the worker.

The shared ``kanban_home`` fixture lives in conftest.py.
"""
