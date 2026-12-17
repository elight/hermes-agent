"""Reclaim superseded install-environment generations: trash-move, never delete outright.

``hermes pm gc`` already collects the whole state dir of a *deleted* checkout
(:mod:`pm.install_states`) and the superseded generations of the *running* checkout
(:func:`hermes_cli.runtime_state.collect_generations`). What nothing reclaimed was the middle
case: generations superseded in the ``environments/`` of every OTHER install, and the side
environments under ``test-environment/`` (which have no lease machinery at all). Twenty-three
of those held 10.4 GB on the fleet host until ops deleted them by hand (2026-12-06).

This sweep visits every keyed install state and, under its install lock, trash-moves a
generation only when every one of these holds (the worktree-sweep safety bar, re-checked per
generation at removal time, not from a stale plan):

* the newest mtime anywhere inside is older than ``min_age_seconds`` (a fresh file anywhere —
  a rebuild that resumes, a sync that re-seeds — re-pins the whole generation);
* the generation is named by no live selection record: not facts.json (selected or ``previous``
  history) and not ``test-environment/active.json``. Unreadable records keep everything — a
  record this process cannot read proves nothing about what it selects;
* no kernel lease is held on it (:func:`hermes_cli.runtime_state.leases_held`), and dependency
  generations without the ``.lease-managed`` marker are kept: pre-lease trees have no lease
  story to check, and :func:`hermes_cli.runtime_state.collect_generations` keeps them too;
* no live process has its cwd or an open descriptor inside — the same ``/proc`` scan
  (``hermes_cli.worktree_sweep.live_process_pids``) the worktree sweep applies to trees.

Removal is a rename into ``installs/.trash/<UTC-stamp>/<key>-<kind>-<generation>``, so a
mistake is recoverable until the retention window passes; expired batches are purged by a
later pass. Non-keyed siblings of the state dirs (``uv-cache``, ``leases``, tool entries) are
never candidates.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
from typing import Callable, Optional, Sequence

from pm.filesystem import long_root

logger = logging.getLogger(__name__)

DEFAULT_MIN_AGE_SECONDS = 2 * 86400
DEFAULT_TRASH_RETENTION_SECONDS = 7 * 86400
TRASH_DIR_NAME = ".trash"
_TRASH_STAMP = "%Y%m%dT%H%M%SZ"
# ``pm.environments.install_key`` output: nothing else under installs/ is checkout state.
_STATE_KEY = re.compile(r"[0-9a-f]{16}")
# ``pm.operations._ensure_generation`` side-environment generations (validated on read there).
_SIDE_GENERATION = re.compile(r"gen-[0-9a-f]{32}")


@dataclass
class EnvironmentGcResult:
    """``moved``: trash destinations (planned moves under ``dry_run``); ``purged``: trash batches."""

    moved: list[Path] = field(default_factory=list)
    purged: list[Path] = field(default_factory=list)
    dry_run: bool = False

    def summary(self) -> str:
        move, purge = ("would move", "would purge") if self.dry_run else ("moved", "purged")
        return (f"{move} {len(self.moved)} install-environment generation(s) to trash, "
                f"{purge} {len(self.purged)} expired trash batch(es)")


def _referenced(state: Path) -> Optional[set[Path]]:
    """Paths the live selection records name, or ``None`` when they cannot be read.

    ``None`` means "keep everything in this install": the same fail-closed reading
    ``pm.environments._recorded_venv`` gives a corrupt record, applied to a sweep instead of a
    launch. Environment values are compared against the candidate tree itself, so a venv path
    inside the generation counts as naming the generation."""
    referenced: set[Path] = set()
    try:
        packages = json.loads((state / "facts.json").read_text(encoding="utf-8-sig"))["packages"]
        if not isinstance(packages, dict):
            raise ValueError("packages is not a mapping")
        for fact in packages.values():
            referenced |= _environment_values(fact)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        logger.debug("install %s has unreadable dependency facts; keeping its generations", state)
        return None
    active = state / "test-environment" / "active.json"
    try:
        generation = json.loads(active.read_text(encoding="utf-8-sig"))["generation"]
        if not isinstance(generation, str) or not _SIDE_GENERATION.fullmatch(generation):
            raise ValueError(f"invalid side-environment selection: {active}")
        referenced.add((state / "test-environment" / generation).resolve())
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        logger.debug("install %s has an unreadable test-environment selection; keeping it", state)
        return None
    return referenced


def _environment_values(node) -> set[Path]:
    """Every non-empty ``"environment"`` string anywhere below *node* (selected fact and the
    ``previous`` history: a dead selection falls back to a previous pin, which is still live)."""
    found: set[Path] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "environment" and isinstance(value, str) and value:
                found.add(Path(value).resolve())
            else:
                found |= _environment_values(value)
    elif isinstance(node, list):
        for item in node:
            found |= _environment_values(item)
    return found


def _names(referenced: set[Path], generation: Path) -> bool:
    resolved = generation.resolve()
    return any(path == resolved or resolved in path.parents for path in referenced)


def _idle_since(directory: Path, cutoff: float) -> bool:
    """True when nothing at or below *directory* has an mtime at or after *cutoff*. The walk
    bails on the first recent entry; an entry this process cannot even stat counts as recent —
    a sweep must not remove what it cannot prove idle."""
    try:
        if directory.lstat().st_mtime >= cutoff:
            return False
        for dirpath, dirnames, filenames in os.walk(directory):
            for name in (*dirnames, *filenames):
                try:
                    if os.lstat(os.path.join(dirpath, name)).st_mtime >= cutoff:
                        return False
                except OSError:
                    return False
    except OSError:
        return False
    return True


def _candidates(state: Path) -> list[tuple[str, Path]]:
    """Generation directories the sweep may even look at: dependency generations that carry the
    lease marker (pre-lease trees are kept by doctrine) and ``gen-*`` side-environment
    directories. Everything else — scratch, dot-dirs, symlinks, unknown shapes — stays."""
    found: list[tuple[str, Path]] = []
    for kind in ("environments", "test-environment"):
        root = state / kind
        if not root.is_dir():
            continue
        for generation in sorted(root.iterdir()):
            if generation.is_symlink() or not generation.is_dir() or generation.name.startswith("."):
                continue
            if kind == "environments":
                if (generation / ".lease-managed").is_file():
                    found.append((kind, generation))
            elif _SIDE_GENERATION.fullmatch(generation.name):
                found.append((kind, generation))
    return found


def _live_processes_inside(paths: Sequence[Path]) -> dict[str, list[int]]:
    """Worktree-sweep liveness: a process whose cwd or open fd sits inside one of *paths*.
    Without the scanner there is no liveness proof, and no proof means nothing gets removed."""
    try:
        from hermes_cli.worktree_sweep import live_process_pids
    except ImportError:
        logger.warning("liveness probe unavailable; keeping every candidate generation")
        return {str(path): [0] for path in paths}
    return live_process_pids(list(paths))


def _lease_held(generation: Path) -> bool:
    try:
        from hermes_cli.runtime_state import leases_held
    except ImportError:
        return True  # no lease probe means no proof of expiry: keep
    return leases_held(generation)


def _trash_batch(installs: Path, now: float) -> Path:
    return installs / TRASH_DIR_NAME / time.strftime(_TRASH_STAMP, time.gmtime(now))


def _trash_move(installs: Path, state: Path, kind: str, generation: Path,
                now: float, dry_run: bool) -> Optional[Path]:
    destination = _trash_batch(installs, now) / f"{state.name}-{kind}-{generation.name}"
    if dry_run:
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(long_root(generation), long_root(destination))
    except OSError as exc:
        logger.warning("cannot trash %s: %s", generation, exc)
        return None
    return destination


def _purge_trash(installs: Path, *, retention: float, now: float, dry_run: bool) -> list[Path]:
    """Remove trash batches stamped older than *retention*. A batch directory this process
    cannot name as one of ours (no parseable stamp) is never touched."""
    root = installs / TRASH_DIR_NAME
    purged: list[Path] = []
    if not root.is_dir():
        return purged
    for batch in sorted(root.iterdir()):
        try:
            age = now - calendar.timegm(time.strptime(batch.name, _TRASH_STAMP))
        except ValueError:
            continue
        if age < retention:
            continue
        if not dry_run:
            shutil.rmtree(long_root(batch), ignore_errors=True)
            if batch.exists():
                continue  # partly removed: retried next pass, still reported once it dies
        purged.append(batch)
    return purged


def sweep_environment_generations(
    installs: Path,
    *,
    min_age_seconds: float = DEFAULT_MIN_AGE_SECONDS,
    trash_retention_seconds: float = DEFAULT_TRASH_RETENTION_SECONDS,
    dry_run: bool = False,
    now: Optional[float] = None,
    live_check: Optional[Callable[[Sequence[Path]], dict[str, list[int]]]] = None,
    lease_check: Optional[Callable[[Path], bool]] = None,
) -> EnvironmentGcResult:
    """Trash-move superseded install-environment generations under *installs*; see the module
    docstring for the safety bar. Returns trash destinations and purged batches (planned ones
    under *dry_run*); safe to run concurrently with installs — every state dir is judged under
    its own install lock, and a state under lock is skipped, not queued."""
    from pm.install_states import _install_lock  # same package: the lock installers take too

    moment = time.time() if now is None else now
    probe_live = live_check or _live_processes_inside
    probe_lease = lease_check or _lease_held
    cutoff = moment - min_age_seconds
    result = EnvironmentGcResult(dry_run=dry_run)
    if installs.is_dir():
        for state in sorted(installs.iterdir()):
            if not state.is_dir() or state.is_symlink() or not _STATE_KEY.fullmatch(state.name):
                continue
            candidates = _candidates(state)
            if not candidates:
                continue
            moved: list[Path] = []
            with _install_lock(state) as held:
                if not held:
                    logger.debug("install %s is being installed into; skipped", state.name)
                    continue
                referenced = _referenced(state)
                eligible = [(kind, generation) for kind, generation in candidates
                            if referenced is not None and not _names(referenced, generation)
                            and _idle_since(generation, cutoff) and not probe_lease(generation)]
                if eligible:
                    live = probe_live([generation for _, generation in eligible])
                    for kind, generation in eligible:
                        if str(generation) in live:
                            continue
                        destination = _trash_move(installs, state, kind, generation, moment, dry_run)
                        if destination is not None:
                            moved.append(destination)
                if moved and not dry_run:
                    _clean_lease_dirs(state)
            result.moved.extend(moved)
            for destination in moved:
                logger.info("trashed superseded generation %s", destination.name)
    result.purged = _purge_trash(installs, retention=trash_retention_seconds,
                                 now=moment, dry_run=dry_run)
    return result


def _clean_lease_dirs(state: Path) -> None:
    """Drop lease directories whose generation is gone (best effort — an unheld empty lease dir
    is invisible to space and bounded until the next pass)."""
    try:
        from hermes_cli.runtime_state import collect_lease_dirs
    except ImportError:
        return
    collect_lease_dirs(state / "leases" / "environments", state / "environments")
