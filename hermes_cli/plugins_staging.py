"""Reaps plugin staging dirs a killed install/update/repin run orphaned.

``tempfile.TemporaryDirectory`` cleans up only on normal exit, so a SIGKILL (OOM, dispatcher
reclaim, interrupted terminal) leaves the half-built clone — 200MB+ for a big plugin — beside
the plugins it staged for, forever. The reap runs on every start (``post_update``'s home step
plus ``boot_bootstrap``'s settled-revision recheck) and before each new staging operation.

Only exact tempfile names die: ``<prefix><8 chars of [a-z0-9_]>``. Installer artifacts that
merely share a prefix (``.install-metadata.json``, ``.update-incomplete``, ``.install-stamp.*``)
cannot match, so no sweep can catch them.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Iterator, Optional

from hermes_cli.fs_utils import rmtree_force
from hermes_cli.plugin_identity import STAGING_PREFIXES, is_skipped_plugin_dir
from hermes_constants import get_hermes_home
from pm.filesystem import long_root

logger = logging.getLogger(__name__)

# The biggest clone observed (hindsight, ~217MB) takes minutes; 24h is orders of magnitude of
# headroom. The threshold errs one way deliberately: a young dir is assumed to belong to a live
# installer and survives this boot (dying next one is harmless), while deleting an in-flight
# clone would fail a slow-but-live install.
STALE_STAGING_MAX_AGE_SECONDS = 24 * 3600

# tempfile's random suffix is exactly 8 chars from [a-z0-9_]; the full grammar is required, so
# a prefix-sharing non-staging name can never match.
_STAGING_NAME = re.compile(rf"^(?:{'|'.join(re.escape(p) for p in STAGING_PREFIXES)})[a-z0-9_]{{8}}$")
_MANIFEST_NAMES = ("plugin.yaml", "plugin.yml", "plugin.json")


def _dir_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda exc: None):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _has_manifest(path: Path) -> bool:
    """A manifest-bearing directory is a plugin tree, never a category: what sits inside a
    plugin belongs to the plugin, and no sweep walks in there."""
    return any((path / name).exists() for name in _MANIFEST_NAMES)


def _candidate_paths(plugins_dir: Path) -> Iterator[Path]:
    """The staging dirs *plugins_dir* can hold: its own, plus those in category directories
    (``plugins_transaction`` stages in ``target.parent``, the category for a nested plugin).
    Mirrors discovery: a manifest-bearing dir is a plugin and is never descended."""
    try:
        children = sorted(plugins_dir.iterdir())
    except OSError:
        return
    for child in children:
        if _STAGING_NAME.match(child.name):
            yield child
        elif child.is_dir() and not is_skipped_plugin_dir(child.name) and not _has_manifest(child):
            try:
                yield from (sub for sub in sorted(child.iterdir()) if _STAGING_NAME.match(sub.name))
            except OSError:
                pass


def reap_stale_plugin_staging(plugins_dir: Path | str, *,
                              max_age_seconds: float = STALE_STAGING_MAX_AGE_SECONDS,
                              now: Optional[float] = None) -> dict:
    """Delete the staging dirs under *plugins_dir* untouched for *max_age_seconds*, as a killed
    run leaves them. Best-effort by contract: a reap must never break the operation that asked
    for it, so every filesystem failure is logged and skipped.

    Returns ``{"reaped": int, "bytes": int, "removed": list[str]}``."""
    result = {"reaped": 0, "bytes": 0, "removed": []}
    cutoff = (time.time() if now is None else now) - max_age_seconds
    for path in _candidate_paths(Path(plugins_dir)):
        try:
            if path.is_symlink() or not path.is_dir() or path.stat().st_mtime > cutoff:
                continue
            freed = _dir_bytes(path)
            rmtree_force(long_root(path))
            result["reaped"] += 1
            result["bytes"] += freed
            result["removed"].append(os.fspath(path))
        except OSError as exc:
            logger.warning("plugin staging reaper: could not remove %s: %s", path, exc)
    if result["reaped"]:
        logger.info("plugin staging reaper: removed %d orphan staging dir(s) (%d bytes) under %s",
                    result["reaped"], result["bytes"], plugins_dir)
    return result


def reap_home_plugin_staging() -> dict:
    """Reap the active profile home's plugins tree, in the shape a home maintenance step returns."""
    return {"ok": True, **reap_stale_plugin_staging(get_hermes_home() / "plugins")}


@contextlib.contextmanager
def staging_directory(prefix: str, parent: Path | str):
    """A staging ``TemporaryDirectory`` named *prefix* + tempfile suffix under *parent*, after
    reaping the stale siblings a killed earlier run left there. Normal-exit cleanup stays
    ``TemporaryDirectory``'s own; this only reaps what its context manager cannot reach."""
    reap_stale_plugin_staging(parent)
    with tempfile.TemporaryDirectory(prefix=prefix, dir=str(parent)) as tmp:
        yield tmp
