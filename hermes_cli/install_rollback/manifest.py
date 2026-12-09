"""The checkpoint manifest: schema, change-ids, actor bookkeeping, the deny-list.

One ``manifest.json`` per change describes everything a restore must put back:
the checkout's previous commit/ref, the plugin install-metadata as it was, and
every declared config file / plugin directory with a sha256 and either a copy
inside the checkpoint or a pointer to a fresh ``config_backups`` copy. Writers
build the manifest in a ``.building`` sibling and rename it into place, so a
checkpoint directory either describes a complete change or does not exist.

The deny-list is the data boundary: session/state/kanban databases (and their
WAL/SHM/journal sidecars) are DATA, never install state, and R0 checkpoints
only paths inside the Hermes home. It is enforced at checkpoint time AND again
at restore time so a hand-tampered manifest cannot drag a database along.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
from datetime import datetime, timezone, UTC
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from hermes_cli.install_rollback.errors import (
    DeniedPathError,
    SchemaMigrationUndeclaredError,
    UnknownChangeError,
)

MANIFEST_SCHEMA = 1
STORE_SUBDIR = "install-checkpoints"
MANIFEST_NAME = "manifest.json"
COPIES_SUBDIR = "copies"
#: How many change directories the store keeps; older ones are pruned on create.
CHANGE_ID_KEEP = 10
#: The plugin installer's metadata file, home-relative. RESTORED by design —
#: it is install bookkeeping, not session data.
PLUGIN_METADATA_REL = "plugins/.install-metadata.json"

CHANGE_ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{6}$")

# Data files the rollback core must never copy or restore, matched as home-
# relative path suffixes/dirs. Fail-closed list: unknown db-ish extensions deny.
_DB_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite", ".sqlite3")
# The checkpoint store must never checkpoint itself; the live checkout moves
# through git (commit+ref), never through a file copy. Plugin trees KEEP their
# own `.git` (that is their pinned revision), so no blanket .git denial.
_DENIED_DIR_NAMES = frozenset({STORE_SUBDIR})
_CHECKOUT_ROOT = "hermes-agent"

_GIT_TIMEOUT = 120


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_change_id(now: datetime | None = None) -> str:
    """``20261209T124530Z-a1b2c3``: UTC stamp + random suffix, lexically newest = newest."""
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(3)}"


# ── actor bookkeeping (ADVISORY, NOT SECURITY) ──────────────────────────────
# These environment probes only annotate WHO LIKELY RAN the command, for the
# manifest and receipts. Anyone who can set an environment variable can claim
# any actor — this is neither authentication nor a policy gate. Enforcing
# lanes (R1/R2/R3, not this module) would need a real gate; do not read
# ``actor`` as a permission.
_AGENT_ENV_VARS = ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID", "HERMES_SESSION_PLATFORM")


def detect_actor(environ: dict[str, str] | None = None) -> tuple[str, str]:
    """Advisory ``(actor, basis)``: ``cron`` / ``agent`` / ``human`` + what matched."""
    env = os.environ if environ is None else environ
    if (env.get("HERMES_SESSION_SOURCE") or "").strip().lower() == "cron" or env.get("HERMES_CRON_JOB_ID"):
        return "cron", "cron session env"
    for var in _AGENT_ENV_VARS:
        if (env.get(var) or "").strip():
            return "agent", f"env:{var}"
    return "human", "no agent/cron session env"


# ── path validation / deny-list ──────────────────────────────────────────────

def is_denied_rel(rel: str) -> bool:
    """Whether a home-relative posix path names data (a database), the store, or the checkout."""
    parts = PurePosixPath(rel).parts
    if not parts or any(part in _DENIED_DIR_NAMES for part in parts):
        return True
    if parts[0] == _CHECKOUT_ROOT:  # code moves by git commit/ref, not by copied files
        return True
    name = parts[-1].lower()
    return any(name.endswith(suffix) for suffix in _DB_SUFFIXES)


def allowed_rel(home: Path, path: Path | str) -> str:
    """Home-relative posix path for ``path``, or :class:`DeniedPathError`.

    Absolute paths must resolve INSIDE ``home`` (a ``..`` or symlink escape
    lands outside and is refused); the R0 contract is home-internal files
    only. Denied categories: the deny-list above, and anything that is not a
    real path under this home.
    """
    candidate = Path(path)
    base = home.resolve()
    resolved = (candidate if candidate.is_absolute() else home / candidate).resolve()
    try:
        rel = resolved.relative_to(base)
    except ValueError as exc:
        raise DeniedPathError(f"{path}: checkpointed paths must live inside {home}") from exc
    rel_text = rel.as_posix()
    if not rel_text or rel_text == ".":
        raise DeniedPathError(f"{path}: the home itself is not a checkpointable path")
    if is_denied_rel(rel_text):
        raise DeniedPathError(f"{path}: session/state/kanban data is never checkpointed or restored")
    return rel_text


def validate_paths(home: Path, paths: Iterable[Path | str]) -> list[str]:
    """Validate EVERY declared path before any staging write (fail closed early)."""
    return [allowed_rel(home, p) for p in paths]


def validate_schema_migrations(migrations: Iterable[Any]) -> list[dict]:
    """Normalise declared migrations; refuse any entry with neither down-step nor snapshot.

    A code rollback under a migrated schema needs a declared way back (the
    parent card rule); an undeclared migration checkpoints a change we could
    restore UNSAFELY, so the whole checkpoint is refused up front.
    """
    out: list[dict] = []
    for entry in migrations:
        if not isinstance(entry, dict):
            raise SchemaMigrationUndeclaredError(f"schema migration entry is not a mapping: {entry!r}")
        down = str(entry.get("down_step") or "").strip()
        snapshot = str(entry.get("snapshot_id") or "").strip()
        if not down and not snapshot:
            name = entry.get("name") or entry.get("id") or "?"
            raise SchemaMigrationUndeclaredError(
                f"schema migration {name!r} declares no down-step command and no snapshot id; "
                "refusing to checkpoint a change that could roll code back under a migrated store")
        out.append({**entry, "down_step": down or None, "snapshot_id": snapshot or None})
    return out


# ── manifest IO ──────────────────────────────────────────────────────────────

def write_manifest(directory: Path, manifest: dict) -> None:
    """Atomically publish ``manifest.json`` (fsync'd bytes; torn writes impossible)."""
    from pm.filesystem import durable_write_bytes

    payload = (json.dumps(manifest, indent=2, sort_keys=False, default=str) + "\n").encode("utf-8")
    durable_write_bytes(directory / MANIFEST_NAME, payload)


def load_manifest(checkpoint_dir: Path) -> dict:
    """The manifest in ``checkpoint_dir``; :class:`UnknownChangeError` if absent/unreadable."""
    path = checkpoint_dir / MANIFEST_NAME
    if not path.is_file():
        raise UnknownChangeError(f"no checkpoint manifest at {checkpoint_dir.name}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise UnknownChangeError(f"checkpoint {checkpoint_dir.name} manifest unreadable: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        raise UnknownChangeError(f"checkpoint {checkpoint_dir.name}: unsupported manifest schema")
    return data


# ── read-only checkout probe ─────────────────────────────────────────────────

def git_bin() -> str:
    return shutil.which("git") or "git"


def git_out(cwd: Path, *args: str) -> str | None:
    """stdout of a read-only git command, or None (never raises)."""
    try:
        cp = subprocess.run([git_bin(), *args], cwd=str(cwd), capture_output=True, text=True,
                            encoding="utf-8", errors="replace", check=False,
                            stdin=subprocess.DEVNULL, timeout=_GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    return cp.stdout.strip() if cp.returncode == 0 else None


def git_snapshot(checkout: Path) -> dict | None:
    """``{path, commit, ref, dirty}`` for a git checkout, or None when it is not one.

    This is what a rollback restores TO: the commit and branch/ref recorded
    before the lane's change, never a file copy of the tree (git itself is the
    transport for code).
    """
    commit = git_out(checkout, "rev-parse", "HEAD")
    if not commit:
        return None
    ref = git_out(checkout, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
    return {"path": str(checkout), "commit": commit, "ref": ref,
            "dirty": bool(git_out(checkout, "status", "--porcelain"))}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
