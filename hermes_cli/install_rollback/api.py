"""The checkpoint API future lanes call: :func:`begin_change` / :func:`complete_change`.

The contract (R0, card t_295ae50a): a lane takes a checkpoint BEFORE its first
live write. ``begin_change`` records the checkout commit/ref, the plugin
install-metadata, and every declared config file / plugin directory inside a
fresh ``<home>/install-checkpoints/<change-id>/`` directory, built in a
``.building`` sibling and renamed into place — the checkpoint either fully
exists or not at all. ``complete_change`` books the lane's outcome afterwards.
Restoring lives in :mod:`hermes_cli.install_rollback.restore`.

Nothing in this package is wired into ``hermes update``, the plugin commands,
or any writer yet (dormant ship): the later lane cards adopt it at their
commit points.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any, Iterable, Optional

from hermes_cli.install_rollback import manifest as mf
from hermes_cli.install_rollback.errors import DeniedPathError
from hermes_cli.install_rollback.receipts import write_receipt

_BUILDING_SUFFIX = ".building"


def home_path(home: Path | str | None = None) -> Path:
    from hermes_constants import get_hermes_home

    return Path(home) if home is not None else get_hermes_home()


def store_dir(home: Path | str | None = None) -> Path:
    """``<home>/install-checkpoints/`` — the store root (created lazily by begin)."""
    return home_path(home) / mf.STORE_SUBDIR


def default_checkout_dir(home: Path) -> Path:
    """The live checkout this home serves: ``<home>/hermes-agent``."""
    return home / "hermes-agent"


def begin_change(*, name: str = "", config_files: Iterable[Path | str] = (),
                 plugin_dirs: Iterable[Path | str] = (), schema_migrations: Iterable[Any] = (),
                 checkout: Path | str | None = None, home: Path | str | None = None,
                 command: Optional[str] = None, actor: Optional[str] = None,
                 keep: int = mf.CHANGE_ID_KEEP) -> str:
    """Record the pre-change state of a planned install change; return its change-id.

    Call this BEFORE any live write of the change. The store is per-home (it
    follows this process's Hermes home, exactly like the CLI that will restore
    it); a lane serving a profile should pass that profile's ``home``. Declared
    paths must be inside
    the Hermes home and are refused (fail closed, before staging anything) when
    they name session/state/kanban data. Declared schema migrations must each
    carry a ``down_step`` command or a ``snapshot_id`` or the checkpoint is
    refused outright. ``actor``/``command`` default to the ADVISORY environment
    detection (see :func:`hermes_cli.install_rollback.manifest.detect_actor` —
    bookkeeping, not security).
    """
    resolved_home = home_path(home)
    migrations = mf.validate_schema_migrations(schema_migrations)
    cfg_rels = mf.validate_paths(resolved_home, config_files)
    dir_rels = mf.validate_paths(resolved_home, plugin_dirs)

    change_id = mf.new_change_id()
    store = store_dir(resolved_home)
    store.mkdir(parents=True, exist_ok=True)
    build = store / (change_id + _BUILDING_SUFFIX)
    detected, basis = mf.detect_actor()
    record: dict = {
        "schema": mf.MANIFEST_SCHEMA,
        "change_id": change_id,
        "name": name,
        "actor": actor or detected,
        "actor_basis": basis if actor is None else "caller-declared",
        "command": command if command is not None else " ".join(sys.argv),
        "created_at": mf.utc_now_iso(),
        "outcome": None,
        "completed_at": None,
        "schema_migrations": migrations,
        "config_files": [],
        "plugin_dirs": [],
        "plugin_metadata": None,
        "checkout": None,
    }
    try:
        build.mkdir(parents=True)
        record["config_files"] = [_stage_config(resolved_home, build, rel) for rel in cfg_rels]
        record["plugin_dirs"] = [_stage_plugin_dir(resolved_home, build, rel) for rel in dir_rels]
        record["plugin_metadata"] = _stage_plugin_metadata(resolved_home, build)
        record["checkout"] = mf.git_snapshot(Path(checkout) if checkout is not None
                                             else default_checkout_dir(resolved_home))
        mf.write_manifest(build, record)
        final = store / change_id
        shutil.rmtree(final, ignore_errors=True)  # a same-id survivor is garbage (id is random)
        build.replace(final)  # atomic publish within the store (same filesystem)
    except BaseException:
        shutil.rmtree(build, ignore_errors=True)
        raise
    prune_store(store, keep)
    write_receipt(kind="checkpoint", change_id=change_id, actor=record["actor"],
                  command=record["command"], outcome="begun",
                  steps=[{"name": "checkpoint", "ok": True, "detail": name}],
                  facts={"config_files": len(record["config_files"]),
                         "plugin_dirs": len(record["plugin_dirs"]),
                         "checkout_commit": (record["checkout"] or {}).get("commit")})
    return change_id


def complete_change(change_id: str, outcome: str, *, home: Path | str | None = None) -> dict:
    """Book the lane's outcome (``ok``/``failed``/``reverted``/…) on the checkpoint."""
    resolved = store_dir(home) / change_id
    record = mf.load_manifest(resolved)
    record["outcome"] = str(outcome)
    record["completed_at"] = mf.utc_now_iso()
    mf.write_manifest(resolved, record)
    write_receipt(kind="complete", change_id=change_id, actor=record.get("actor", ""),
                  command=record.get("command", ""), outcome=str(outcome),
                  steps=[{"name": "complete", "ok": True, "detail": str(outcome)}])
    return record


def list_checkpoints(home: Path | str | None = None) -> list[dict]:
    """Every readable checkpoint, newest first (unreadable strays are skipped)."""
    store = store_dir(home)
    if not store.is_dir():
        return []
    out = []
    for entry in sorted(store.iterdir(), key=lambda p: p.name, reverse=True):
        if not entry.is_dir() or not mf.CHANGE_ID_RE.match(entry.name):
            continue
        try:
            out.append(mf.load_manifest(entry))
        except Exception:  # health: allow BLE001 -- listing must survive any stray dir
            continue
    return out


def prune_store(store: Path, keep: int = mf.CHANGE_ID_KEEP) -> list[str]:
    """Keep the newest ``keep`` change dirs; return the pruned ids (prune on create)."""
    if not store.is_dir():
        return []
    dirs = sorted((d for d in store.iterdir()
                   if d.is_dir() and mf.CHANGE_ID_RE.match(d.name)),
                  key=lambda d: d.name, reverse=True)
    pruned = []
    for stale in dirs[keep:]:
        shutil.rmtree(stale, ignore_errors=True)
        pruned.append(stale.name)
    return pruned


# ── staging helpers (all writes land under `build`; rename publishes them) ───

def _stage_config(home: Path, build: Path, rel: str) -> dict:
    """One config-file entry: sha256 + pointer to a fresh ``config_backups`` copy, else a copy."""
    src = home / rel
    entry = {"path": rel, "sha256": None, "copy": None, "backup": None, "absent": not src.is_file()}
    if entry["absent"]:
        return entry  # restore will delete whatever appears at this path
    entry["sha256"] = mf.sha256_file(src)
    pointer = _fresh_backup_pointer(home, src, entry["sha256"])
    if pointer is not None:
        entry["backup"] = pointer  # config_backups already holds the identical bytes — reference it
        return entry
    dest = build / mf.COPIES_SUBDIR / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    entry["copy"] = f"{mf.COPIES_SUBDIR}/{rel}"
    return entry


def _fresh_backup_pointer(home: Path, src: Path, sha: str) -> Optional[str]:
    """Home-relative pointer when the newest ``config_backups`` copy is byte-identical."""
    from hermes_cli import config_backups

    newest = config_backups.list_config_backups(src)[:1]
    if not newest:
        return None
    try:
        if mf.sha256_file(newest[0]) != sha:
            return None
    except OSError:
        return None
    try:
        return newest[0].resolve().relative_to(home.resolve()).as_posix()
    except ValueError:
        return None  # backups dir redirected outside the home: not a trustworthy pointer


def _stage_plugin_dir(home: Path, build: Path, rel: str) -> dict:
    """A whole plugin tree copy; every file inside re-passes the deny-list."""
    src = home / rel
    if not src.is_dir():
        return {"path": rel, "absent": True, "copy": None}
    for path in src.rglob("*"):
        mf.allowed_rel(home, path)  # a planted .db under the tree denies the whole checkpoint
    dest = build / mf.COPIES_SUBDIR / "plugins" / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest, symlinks=True)
    return {"path": rel, "absent": False, "copy": f"{mf.COPIES_SUBDIR}/plugins/{rel}"}


def _stage_plugin_metadata(home: Path, build: Path) -> dict:
    """The installer metadata file VERBATIM (raw bytes copied; manifest keeps the summary)."""
    src = home / mf.PLUGIN_METADATA_REL
    base = {"present": False, "path": mf.PLUGIN_METADATA_REL, "sha256": None, "copy": None}
    if not src.is_file():
        return base
    entry = {"present": True, "path": mf.PLUGIN_METADATA_REL,
             "sha256": mf.sha256_file(src), "copy": f"{mf.COPIES_SUBDIR}/plugin-metadata.json"}
    dest = build / mf.COPIES_SUBDIR / "plugin-metadata.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    return entry


__all__ = ["begin_change", "complete_change", "list_checkpoints", "prune_store", "store_dir"]
