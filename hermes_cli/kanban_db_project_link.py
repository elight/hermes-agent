"""Project-link resolution for ``create_task`` (topic module of kanban_db).

Extracted from ``hermes_cli/kanban_db.py`` (t_bdc80dd8 review round 1,
code_health FILE_LINES ratchet) so the kanban facade keeps shrinking. Two
questions live here: does a requested/inherited project resolve, and how is a
project worktree anchored? An unresolvable project link raises — it never
degrades silently to an unlinked scratch task.

Project identity recovery lives in :func:`project_from_source_task`: worker
profiles have their own projects.db while the Kanban DB is shared, so a child
filed by another profile recovers its parent's project from the parent card
itself, without opening the creator's store.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Optional

_log = logging.getLogger(__name__)


def same_dir_workspace(
    kind: Optional[str], path: Optional[str], other_kind: Optional[str], other_path: Optional[str],
) -> bool:
    """True when both workspaces are ``dir`` at absolute, canonically equal paths."""
    if not (kind == other_kind == "dir" and path and other_path):
        return False
    if not (os.path.isabs(str(path)) and os.path.isabs(str(other_path))):
        return False
    return _canonical(path) == _canonical(other_path)


def _canonical(path: str) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _slug_or_none(_pdb: Any, value: str) -> Optional[str]:
    with contextlib.suppress(ValueError):
        return _pdb.normalize_slug(value) or None
    return None


def project_from_source_task(
    source_task: Any, _pdb: Any, project_id: str,
    child_workspace_kind: Optional[str], child_workspace_path: Optional[str],
) -> tuple[Any, Optional[str]]:
    """``(Project, repo)`` recovered from *source_task*, or ``(None, None)`` when it is not a
    qualified project task for this child.

    A ``<repo>/.worktrees/<id>`` worktree source carries the repo + branch convention forward
    (never its literal worktree path). A ``dir`` source qualifies only a child that is itself a
    ``dir`` task in the same directory (:func:`same_dir_workspace`); the child keeps that dir, so
    ``repo`` is None and no worktree or branch is derived."""
    if source_task is None or source_task.project_id != project_id:
        return None, None
    if source_task.workspace_kind == "dir":
        slug = _slug_or_none(_pdb, project_id)
        if slug is None or not same_dir_workspace(
                source_task.workspace_kind, source_task.workspace_path,
                child_workspace_kind, child_workspace_path):
            return None, None
        return _pdb.Project(id=project_id, slug=slug, name=slug, created_at=0,
                            primary_path=str(source_task.workspace_path)), None
    if not (source_task.workspace_kind == "worktree" and source_task.workspace_path):
        return None, None
    source_path = Path(source_task.workspace_path)
    if not (source_path.is_absolute() and source_path.name == source_task.id
            and source_path.parent.name == ".worktrees"):
        return None, None
    slug = None
    if source_task.branch_name:
        prefix, separator, leaf = source_task.branch_name.partition("/")
        if separator and (leaf == source_task.id or leaf.startswith(f"{source_task.id}-")):
            slug = _slug_or_none(_pdb, prefix)
    slug = slug or _slug_or_none(_pdb, project_id)
    if slug is None:
        return None, None
    project_repo = str(source_path.parent.parent)
    return _pdb.Project(id=project_id, slug=slug, name=slug, created_at=0,
                        primary_path=project_repo), project_repo


def board_project_link(read_meta: Callable[[Optional[str]], dict], board: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """``(project_id, owning agent)`` a board scopes new tasks to; ``(None, None)`` when unscoped or
    its metadata is unreadable. The owner is None on boards made before it was recorded."""
    with contextlib.suppress(OSError, ValueError):
        meta = read_meta(board)
        project_id = (meta.get("project_id") or "").strip() or None
        return project_id, (project_id and (meta.get("project_profile") or "").strip()) or None
    return None, None


class MissingProjectOwner(ValueError):
    """A board's recorded owner agent no longer holds its project (agent deleted, or the project
    archived or removed there). Refusing beats a task silently filed without the project."""

    def __init__(self, owner: str, project_id: str):
        super().__init__(
            f"this board's project {project_id!r} belongs to agent {owner!r}, which no longer has it; "
            "re-point the board's project in its settings")


def lookup_project(_pdb: Any, project_id: str, owner: Optional[str]) -> Any:
    """The Project for *project_id*: in the owning agent's store when the board recorded one (a
    task added while any agent is active keeps the board's project; :class:`MissingProjectOwner`
    when that agent no longer has it), else the requesting agent's."""
    if owner:
        project = _pdb.get_profile_project(owner, project_id)
        if project is None:
            raise MissingProjectOwner(owner, project_id)
        return project
    try:
        with _pdb.connect_closing() as conn:
            return _pdb.get_project(conn, project_id)
    except (sqlite3.Error, OSError):
        return None


def resolve_project_link(
    conn: sqlite3.Connection, project_id: Optional[str], project_source_task_id: Optional[str],
    workspace_kind: str, workspace_path: Optional[str], board: str = "?",
    owner: Optional[str] = None,
) -> tuple[Optional[str], Any, Optional[str], str]:
    """``(project_id, project_obj, project_repo, workspace_kind)`` for ``create_task``.

    A project-linked task is anchored to the project's primary repo as a
    worktree with a deterministic branch (slug + task id). Projects live in the
    creator's per-profile projects.db, but the stored repo path is absolute so
    the cross-profile dispatcher needs no projects.db access. ``project_repo``
    is set when the worktree path must still be derived from the new task id.
    Inherited projects recover through :func:`project_from_source_task`, so a
    ``dir`` parent hands a same-dir child its shared directory without ever
    anchoring a worktree. When a board recorded an owning agent, lookup is
    restricted to that agent and :class:`MissingProjectOwner` fails closed.
    """
    project_id = (str(project_id).strip() or None) if project_id is not None else None
    if not project_id:
        return None, None, None, workspace_kind
    from hermes_cli import projects_db as _pdb

    project_repo: Optional[str] = None
    if owner:
        project_obj = lookup_project(_pdb, project_id, owner)
    else:
        try:
            with _pdb.connect_closing() as _pconn:
                project_obj = _pdb.get_project(_pconn, project_id)
        except (sqlite3.Error, OSError) as exc:
            _log.debug("projects.db lookup for %r failed: %s", project_id, exc)
            project_obj = None
    if project_obj is None and project_source_task_id and not owner:
        from hermes_cli.kanban_db import get_task

        project_obj, project_repo = project_from_source_task(
            get_task(conn, str(project_source_task_id)), _pdb, project_id,
            workspace_kind, workspace_path,
        )
        if project_obj is not None and workspace_kind == "scratch":
            workspace_kind = "worktree"
    if project_obj is None:
        raise ValueError(
            f"project '{project_id}' does not resolve for board '{board}': no "
            "such id/slug in this profile's projects.db (and no usable "
            "project_source_task_id). Refusing to degrade silently to an "
            "unlinked scratch task — fix the reference, or request no project "
            "(project_id='' / workspace_kind='scratch')."
        )
    if project_obj.primary_path is None and project_repo is None:
        raise ValueError(
            f"project '{project_obj.slug}' ({project_obj.id}) on board "
            f"'{board}' has no primary repo path to anchor the task; give the "
            "project a folder or request no project (project_id='')."
        )
    # Canonicalise (a slug may have been passed) and anchor the worktree
    # under the project's primary repo. A dir-child recovery arrives with
    # workspace_kind='dir' and repo=None, so neither promotion below fires and
    # the child keeps its shared directory.
    if workspace_kind == "scratch" and project_obj.primary_path:
        workspace_kind = "worktree"
    if workspace_kind == "worktree" and workspace_path is None and project_obj.primary_path:
        # Concrete path is deferred to the insert loop: a fresh
        # ``<repo>/.worktrees/<task-id>`` keyed on the new task id.
        project_repo = str(project_obj.primary_path)
    return project_obj.id, project_obj, project_repo, workspace_kind
