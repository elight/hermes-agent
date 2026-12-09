"""Workspace resolution (worktree) and scratch-cleanup containment
(split of tests/hermes_cli/test_kanban_db.py, t_cf477acc)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_workspace as kbw


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "kanban@example.com"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Kanban Test"], check=True, capture_output=True, text=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, text=True)


# ---------------------------------------------------------------------------
# Workspace resolution
# ---------------------------------------------------------------------------









def test_worktree_workspace_explicit_target_materializes_linked_worktree(kanban_home, tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    target = repo / ".worktrees" / "custom-task"
    branch = "wt/custom-task"
    with kbc.connect() as conn:
        t = kb.create_task(
            conn,
            title="ship",
            workspace_kind="worktree",
            workspace_path=str(target),
            branch_name=branch,
        )
        task = kb.get_task(conn, t)
        assert task is not None
        ws = kbw.resolve_workspace(task)

    assert ws == target
    assert ws.exists()
    repo_common = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    ws_common = subprocess.run(
        ["git", "-C", str(ws), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert ws_common == repo_common
    listed = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert f"worktree {target}" in listed
    assert f"branch refs/heads/{branch}" in listed


# ---------------------------------------------------------------------------
# Scratch cleanup containment (#28818)
# ---------------------------------------------------------------------------



def test_complete_task_persists_scratch_artifacts_before_cleanup(kanban_home):
    """Completion artifacts from scratch workspaces survive workspace cleanup."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="render chart")
        task = kb.get_task(conn, t)
        ws = kbw.resolve_workspace(task)
        kbw.set_workspace_path(conn, t, ws)
        artifact = ws / "chart.png"
        artifact.write_bytes(b"png-bytes")

        assert kb.complete_task(
            conn,
            t,
            result="ok",
            metadata={"artifacts": [str(artifact)]},
        )

        completed = [e for e in kb.list_events(conn, t) if e.kind == "completed"][-1]
        persisted = Path(completed.payload["artifacts"][0])
        run = kb.latest_run(conn, t)

    assert not ws.exists(), "scratch workspace should still be cleaned up"
    assert persisted.exists(), "artifact copy should survive scratch cleanup"
    assert persisted.parent == kb.task_attachments_dir(t)
    assert persisted.name == "chart.png"
    assert persisted.read_bytes() == b"png-bytes"
    assert str(persisted) != str(artifact)
    assert run is not None
    assert run.metadata["artifacts"] == [str(persisted)]
    with kbc.connect() as conn:
        attachments = kb.list_attachments(conn, t)
    assert [(a.filename, a.stored_path) for a in attachments] == [
        ("chart.png", str(persisted.resolve()))
    ]


def test_review_bound_handoff_preserves_declared_artifacts(kanban_home):
    """A review-bound card's declared files must outlive the reviewer's
    completion — that completion is what cleans the scratch workspace up."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="review bound")
        task = kb.get_task(conn, t)
        ws = kbw.resolve_workspace(task)
        kbw.set_workspace_path(conn, t, ws)
        artifact = ws / "evidence.json"
        artifact.write_bytes(b'{"ok": true}')
        kb.claim_task(conn, t)
        run_id = kb.get_task(conn, t).current_run_id
        assert run_id is not None
        assert kb.request_review(
            conn, t, summary="ready for review",
            metadata={"artifacts": [str(artifact)]}, expected_run_id=run_id)
        handoff = [e for e in kb.list_events(conn, t) if e.kind == "review_requested"][-1]
        assert kb.complete_task(conn, t, summary="approved")
        attachments = kb.list_attachments(conn, t)
    persisted = Path(handoff.payload["artifacts"][0])
    assert not ws.exists(), "scratch workspace should still be cleaned up"
    assert persisted.exists(), "staged copy must survive scratch cleanup"
    assert persisted.parent == kb.task_attachments_dir(t)
    assert persisted.read_bytes() == b'{"ok": true}'
    assert [(a.filename, a.stored_path) for a in attachments] == [
        ("evidence.json", str(persisted.resolve()))
    ]


def test_request_review_rollback_discards_staged_copies(kanban_home):
    """A failure after staging rolls the txn back; the copied file must go
    too, or the retry stages ``evidence_1.json`` next to an orphan."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="review rollback")
        ws = kbw.resolve_workspace(kb.get_task(conn, t))
        kbw.set_workspace_path(conn, t, ws)
        artifact = ws / "evidence.json"
        artifact.write_bytes(b"{}")
        kb.claim_task(conn, t)
        run_id = kb.get_task(conn, t).current_run_id
        kwargs = dict(summary="ready", metadata={"artifacts": [str(artifact)]}, expected_run_id=run_id)

        def _boom(*_a, **_k):
            raise RuntimeError("run bookkeeping failed")

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(kb, "_end_or_synthesize_run", _boom)
            with pytest.raises(RuntimeError):
                kb.request_review(conn, t, **kwargs)
        attachment_dir = kb.task_attachments_dir(t)
        assert kb.get_task(conn, t).status == "running"
        assert not attachment_dir.exists() or not any(attachment_dir.iterdir())
        assert kb.request_review(conn, t, **kwargs)
        assert [a.filename for a in kb.list_attachments(conn, t)] == ["evidence.json"]
        assert sorted(p.name for p in attachment_dir.iterdir()) == ["evidence.json"]


# ---------------------------------------------------------------------------
# Deferred scratch cleanup for parent/child handoff (#33774)
# ---------------------------------------------------------------------------


def test_dir_child_completion_unblocks_deferred_scratch_parent(kanban_home, tmp_path):
    """A non-scratch ('dir') child completing must still sweep its scratch parent.

    Regression for the gap where ``_cleanup_workspace`` returned early for a
    non-scratch task and never ran the parent sweep — leaking the parent's
    deferred scratch dir forever.
    """
    child_dir = tmp_path / "persistent-child"
    child_dir.mkdir()
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="scratch parent")
        child = kb.create_task(
            conn, title="dir child", workspace_kind="dir",
            workspace_path=str(child_dir),
        )
        kb.link_tasks(conn, parent, child)
        p_task = kb.get_task(conn, parent)
        parent_ws = kbw.resolve_workspace(p_task)
        kbw.set_workspace_path(conn, parent, parent_ws)

        kb.add_comment(conn, parent, "worker", "deliverable: none")  # teardown regression fixture ships nothing
        kb.complete_task(conn, parent, result="handoff")
        assert parent_ws.exists(), "deferred while dir child active"

        kb.add_comment(conn, child, "worker", "deliverable: none")
        kb.complete_task(conn, child, result="built")

    assert not parent_ws.exists(), (
        "A 'dir' child completing must trigger the parent scratch sweep"
    )
    assert child_dir.exists(), "Non-scratch 'dir' child workspace is never deleted"


def test_is_managed_scratch_path_rejects_kanban_metadata_subtrees(kanban_home):
    """Hermes' own DB/metadata/log subtrees under ``<kanban_home>/kanban`` are NOT managed.

    Regression guard for the Copilot finding on #28819: a scratch task whose
    ``workspace_path`` was mis-set to the kanban home, the logs dir, or a
    board's metadata dir (i.e. the board root itself, not its ``workspaces/``
    child) must be refused. Without this, the containment check would happily
    ``shutil.rmtree`` Hermes' DB/metadata/logs on task completion.
    """
    kanban_root = kanban_home / "kanban"
    kanban_root.mkdir(parents=True, exist_ok=True)
    assert not kb._is_managed_scratch_path(kanban_root)

    logs_dir = kanban_root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    assert not kb._is_managed_scratch_path(logs_dir)

    board_root = kanban_root / "boards" / "my-board"
    board_root.mkdir(parents=True, exist_ok=True)
    # The board root itself is NOT a managed scratch dir — only the
    # ``workspaces/`` child (and its descendants) are.
    assert not kb._is_managed_scratch_path(board_root)

    # Sibling subtrees of ``workspaces/`` under a board (e.g. its kanban.db
    # or board.json living next to ``workspaces/``) are also not managed.
    board_logs = board_root / "logs"
    board_logs.mkdir(parents=True, exist_ok=True)
    assert not kb._is_managed_scratch_path(board_logs)

    # Now create the board's workspaces dir and a task scratch dir under it —
    # the latter is the only thing the guard should allow.
    board_workspaces = board_root / "workspaces"
    board_workspaces.mkdir(parents=True, exist_ok=True)
    # The workspaces root itself is also NOT managed — deleting it would
    # wipe every task's scratch dir at once.
    assert not kb._is_managed_scratch_path(board_workspaces)
    task_dir = board_workspaces / "task-42"
    task_dir.mkdir(parents=True, exist_ok=True)
    assert kb._is_managed_scratch_path(task_dir)


@pytest.mark.require_symlinks
def test_symlinked_workspaces_root_does_not_widen_scratch_cleanup(kanban_home, tmp_path):
    """A workspaces root that is a symlink to a broad directory must not make
    every path inside the symlink target "managed". Only paths that are
    lexically below the root (i.e. reached through it) are scratch; a path
    named directly inside the target is user data (#28818)."""
    broad = tmp_path / "user-data"
    victim = broad / "project"
    victim.mkdir(parents=True)
    (victim / "keep.txt").write_text("user data", encoding="utf-8")
    ws_root = kanban_home / "kanban" / "workspaces"
    if ws_root.is_dir() and not ws_root.is_symlink():
        ws_root.rmdir()
    ws_root.parent.mkdir(parents=True, exist_ok=True)
    ws_root.symlink_to(broad, target_is_directory=True)

    with kbc.connect() as conn:
        # Legacy explicit-path scratch task pointing straight at user data.
        t = kb.create_task(conn, title="scratch")
        kbw.set_workspace_path(conn, t, victim)
        kb.add_comment(conn, t, "worker", "deliverable: none")  # symlink guard fixture ships nothing
        assert kb.complete_task(conn, t, result="done")
    assert (victim / "keep.txt").is_file()
