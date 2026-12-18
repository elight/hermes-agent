"""Shared dependency generations: content-keyed, immutable, reused across checkouts.

A generation built for one checkout is today addressable only as
``installs/<sha256(checkout path)>/environments/<uuid4>``, so N worktrees of one repo that
resolve to the same dependency set build N copies of it. With
``worktrees.shared_dependency_generations`` (default off; ``HERMES_SHARED_GENERATIONS`` as the
operator/env override) a generation is additionally addressable by its *content*: the install's
``expected_stamp`` -- python pin + ``uv.lock`` + packaging layout + extras + plugin-member
content. Checkouts whose fingerprint matches one already published take it with an import probe
and a lease instead of building.

Immutability is what makes sharing safe: ``uv sync`` deletes and replaces package directories
inside a venv, so a *mutable* shared tree means one worker syncing while another imports. Here
a changed lock produces a different fingerprint and a new generation beside the old; nothing
is ever synced in place, and readers on the old generation keep running until reclaim.

Publication is a ``.published`` marker written after the startup-import probe, never a rename:
uv's editable finder and interpreter shebangs embed the generation's absolute path, so renaming
a finished build would silently retarget them into the void. A directory without the marker is
a half-built (or crashed) build, invisible to reuse, owned by whoever holds the fingerprint's
build lock.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from pathlib import Path

from pm.environments import installs_root, shared_generation_root

LOG = logging.getLogger(__name__)

PUBLISHED_MARKER = ".published"


def shared_generations_enabled() -> bool:
    """May a build publish into, and an install reuse, the shared generation pool?

    Builds are gated; *reading* an existing pool never is (facts may name a pool generation
    long after the flag flips off). Config errors fail closed to a private build, the same
    policy posture as ``security.allow_lazy_installs``.
    """
    # health: allow HX002 -- an operator bridge read before any config exists, exact-value match
    value = os.environ.get("HERMES_SHARED_GENERATIONS", "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value:
        return False
    try:
        from hermes_cli.config import cfg_get, load_config_readonly
    except ModuleNotFoundError as exc:
        return exc.name == "hermes_cli.config" or "hermes_cli.config".startswith(f"{exc.name}.")
    except ImportError:
        return False
    try:
        return cfg_get(load_config_readonly(), "worktrees", "shared_dependency_generations",
                       default=False) is True
    # health: allow BLE001 -- fail-closed config read: any config surprise selects a private build
    except Exception:
        return False


@contextlib.contextmanager
def generation_lock(fingerprint: str):
    """Hold one fingerprint's build lock, waiting until it is held.

    A writer that arrives while another process builds the same content wants to wait and then
    reuse, not fail: an install the user asked for is theirs to wait on. A builder killed
    mid-build loses the lock with its process (kernel-released); its half-built tree is then
    wiped by whoever holds the lock next.
    """
    from pm.filesystem import lock_fd

    locks = shared_generation_root() / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    fd = os.open(locks / f"{fingerprint}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        lock_fd(fd, wait=True)
        yield
    finally:
        os.close(fd)


def published_row(generation: Path) -> dict | None:
    """The publication record of *generation*, or ``None`` while it is (or was) half-built."""
    try:
        row = json.loads((generation / PUBLISHED_MARKER).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict) or row.get("fingerprint") != generation.name:
        return None
    return row


def is_published(generation: Path) -> bool:
    return published_row(generation) is not None


def publish(generation: Path, builder: str) -> None:
    """Vouch for a probed generation: written last, so the directory's completion is atomic
    (a rename would break the absolute paths the build embedded; an absent marker is merely
    retryable)."""
    row = {"fingerprint": generation.name, "builder": builder, "built_at": time.time()}
    marker = generation / PUBLISHED_MARKER
    temporary = marker.with_name(f"{marker.name}.tmp")
    temporary.write_text(json.dumps(row) + "\n", encoding="utf-8")
    os.replace(temporary, marker)


def selected_pool_environments() -> set[Path]:
    """Every environment any install's facts select, resolved.

    The pool belongs to the data root, not to a checkout; a checkout that borrowed the root's
    pool keeps its own facts under its own state dir, and the sweep of those facts is what
    protects a pool generation from reclaim -- and from any destructive rebuild, which would
    rewrite bytes a recorded selection still points at. Shared with the reuse probe for exactly
    that reason: never destroy what another install selected.
    """
    selected = set()
    for facts in installs_root().glob("*/facts.json"):
        try:
            fact = json.loads(facts.read_text(encoding="utf-8-sig")).get("packages", {}).get("venv", {})
        except (OSError, ValueError, AttributeError):
            continue
        value = fact.get("environment") if isinstance(fact, dict) else None
        if isinstance(value, str) and value:
            with contextlib.suppress(OSError):
                selected.add(Path(value).resolve())
    return selected


def _build_lock_held(fingerprint: str) -> bool:
    """True while a builder owns *fingerprint*'s lock (its half-built tree is not litter yet)."""
    from pm.filesystem import lock_fd

    path = shared_generation_root() / "locks" / f"{fingerprint}.lock"
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        return not lock_fd(fd, wait=False)
    finally:
        os.close(fd)


def collect_shared_generations(*, min_age_seconds: float = 86400) -> list[Path]:
    """Reclaim pool generations nothing selects, leases, or is building.

    The same safety rails as ``collect_generations`` (one-day floor, selected, leased), plus a
    crashed builder's tree: protected while its lock is held, collected as litter after the
    floor. ``installs/generations`` never holds an install-state record, so the orphan-state
    sweep leaves the pool alone.
    """
    import shutil

    from hermes_cli.runtime_state import collect_lease_dirs, leases_held
    from pm.filesystem import long_root

    pool = shared_generation_root()
    if not pool.is_dir():
        return []
    selected = selected_pool_environments()
    removed = []
    for generation in sorted(p for p in pool.iterdir() if p.is_dir() and not p.is_symlink()):
        if generation.name == "locks":
            continue
        marker = generation / ".lease-managed"
        if not marker.is_file() or time.time() - marker.stat().st_mtime < min_age_seconds:
            continue
        if _build_lock_held(generation.name):
            continue
        if (generation / "venv").resolve() in selected:
            continue
        if is_published(generation) and leases_held(generation):
            continue
        shutil.rmtree(long_root(generation))
        removed.append(generation)
    collect_lease_dirs(installs_root() / "leases" / "generations", pool)
    return removed
