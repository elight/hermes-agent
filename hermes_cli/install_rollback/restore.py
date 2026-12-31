"""Restore: put every part of a checkpoint back together, or refuse first.

A rollback IS a downgrade, so the restore consults the SAME guard the update
path uses (:mod:`hermes_cli.update_downgrade_guard`, imported not
re-implemented): when ``state.db`` runtime-ledger rows depend on newer code,
the code restore — and therefore the whole all-or-nothing restore — is
refused, with the guard's named recovery point printed verbatim. A partial
restore (config back, code forward) is exactly the mixed state the guard
exists to prevent, so nothing moves when the guard fires.

Ordering: refusals first, then config, plugin metadata, plugin trees, then
the checkout (git moves code; a dirty checkout is restored forcefully — an
explicit rollback means discarding the install tree's local edits), then the
OPTIONAL gateway restart. The restart shells out to ``hermes gateway
restart`` itself, which carries the live-session lifecycle guards
(``-y/--yes/--interrupt``); this module never bypasses them.
"""

from __future__ import annotations

import re
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from typing import Callable, Optional

from hermes_cli.install_rollback import manifest as mf
from hermes_cli.install_rollback.api import default_checkout_dir, home_path, store_dir
from hermes_cli.install_rollback.errors import (
    DeniedPathError,
    RestoreFailedError,
    RestoreRefusedError,
)
from hermes_cli.install_rollback.receipts import write_receipt

_GIT_RESTORE_TIMEOUT = 300
#: The ONLY shape that may enter ``git reset --hard <commit>`` / ``git
#: checkout --force <commit>``: begin_change records full ``rev-parse`` shas,
#: so this pin never false-refuses a legitimate manifest but closes the
#: revspec/flag shapes a tampered one can smuggle into argv.
_CHECKOUT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def restore(change_id: str, *, home: Path | str | None = None, restart: bool = False,
            interrupt: bool = False, profile: Optional[str] = None,
            git_cmd: Optional[list[str]] = None,
            restart_runner: Optional[Callable[[list[str]], int]] = None) -> dict:
    """Restore ALL state recorded by ``change_id``; returns ``{"change_id", "steps", ...}``.

    Refusals (:class:`RestoreRefusedError` / :class:`DeniedPathError`) happen
    before anything moves. Applied-but-broken steps raise
    :class:`RestoreFailedError` with the per-step table. A receipt is written
    for every outcome (ok/failed/refused).
    """
    resolved_home = home_path(home)
    checkpoint = store_dir(resolved_home) / change_id
    record = mf.load_manifest(checkpoint)
    revalidate_manifest(record, home=resolved_home, checkpoint=checkpoint)
    steps: list[dict] = []
    try:
        _guard_downgrade(record, resolved_home, git_cmd, steps)
    except RestoreRefusedError:
        _receipt(record, "refused", steps)
        raise
    _restore_config_files(resolved_home, checkpoint, record, steps)
    _restore_plugin_metadata(resolved_home, checkpoint, record, steps)
    _restore_plugin_dirs(resolved_home, checkpoint, record, steps)
    _restore_checkout(record, resolved_home, git_cmd, steps)
    failed = [s for s in steps if not s["ok"]]
    if failed:
        _receipt(record, "failed", steps)
        raise RestoreFailedError("restore incomplete: " + "; ".join(
            f"{s['name']}: {s['detail']}" for s in failed), steps)
    restarted = False
    if restart:
        restarted = _restart_gateway(steps, profile=profile, interrupt=interrupt,
                                     runner=restart_runner)
    _receipt(record, "ok", steps)
    return {"change_id": change_id, "steps": steps, "restarted": restarted}


def revalidate_manifest(record: dict, *, home: Path, checkpoint: Path) -> None:
    """Fail closed on ANY manifest naming a denied path or an out-of-contract one.

    The begin-time validator (:func:`manifest.validate_paths`) never sees a
    manifest tampered with afterwards, so the same boundary is re-enforced
    here from the manifest alone: every ``path`` must be a non-empty home-
    relative target that stays inside the home and off the deny-list; every
    ``copy`` must resolve inside the checkpoint directory (an absolute value
    replaces the base under pathlib — caught, not trusted); every ``backup``
    must resolve inside the home and off the deny-list; and the ``checkout``
    section must name a sha-shaped commit and a repository inside the home —
    that is where ``git reset --hard`` runs. One violation refuses the whole
    restore before anything moves.
    """
    for entry in record.get("config_files") or []:
        _revalidate_target(record, entry.get("path"), home)
        _revalidate_copy(record, entry.get("copy"), checkpoint)
        _revalidate_backup(record, entry.get("backup"), home)
    for entry in record.get("plugin_dirs") or []:
        _revalidate_target(record, entry.get("path"), home)
        _revalidate_copy(record, entry.get("copy"), checkpoint)
    metadata = record.get("plugin_metadata")
    if metadata is not None and not isinstance(metadata, dict):
        _refuse(record, metadata, "plugin_metadata section is not a mapping")
    metadata = metadata or {}
    if metadata.get("present"):
        _revalidate_target(record, metadata.get("path"), home)
        _revalidate_copy(record, metadata.get("copy"), checkpoint)
    _revalidate_checkout(record, home)


def _refuse(record: dict, named: object, why: str) -> None:
    raise DeniedPathError(
        f"checkpoint {record.get('change_id')} names {named!r}, which rollback may never "
        f"restore ({why})")


def _revalidate_target(record: dict, rel: object, home: Path) -> None:
    if not rel:
        _refuse(record, rel, "empty path")
    try:
        mf.allowed_rel(home, str(rel))  # same containment + deny-list as begin-time
    except DeniedPathError as exc:
        _refuse(record, rel, str(exc))


def _revalidate_copy(record: dict, value: object, checkpoint: Path) -> None:
    """The copy source must live inside THIS checkpoint dir — never elsewhere
    in the home (that would let a manifest read e.g. state.db into a target)."""
    if not value:
        return
    candidate = Path(str(value))
    resolved = (candidate if candidate.is_absolute() else checkpoint / candidate).resolve()
    try:
        resolved.relative_to(checkpoint.resolve())
    except ValueError:
        _refuse(record, value, "copy pointer resolves outside the checkpoint directory")


def _revalidate_backup(record: dict, value: object, home: Path) -> None:
    if not value:
        return
    try:
        mf.allowed_rel(home, str(value))  # inside the home AND off the deny-list
    except DeniedPathError as exc:
        _refuse(record, value, f"backup pointer: {exc}")


def _checkout_dir(snapshot: dict, home: Path) -> Path:
    """The repository the checkout step moves — ONE dialect for the guard, the
    restore, and the revalidation. A missing ``path`` means the default
    checkout, never this process's cwd; a relative ``path`` anchors on the
    home, never on wherever the CLI happened to be launched from."""
    raw = str(snapshot.get("path") or "").strip()
    if not raw:
        return default_checkout_dir(home)
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else home / candidate


def _revalidate_checkout(record: dict, home: Path) -> None:
    """A tampered ``checkout`` must not point ``git reset --hard <commit>`` at
    another repository, nor smuggle a revspec/flag into its argv.

    Containment ONLY (resolve/relative_to), deliberately not
    :func:`manifest.allowed_rel`: its deny-list denies the checkout root
    (``hermes-agent``) for copied FILES on purpose — code moves by commit/ref,
    never by copy — so reusing it here would false-refuse every legitimate
    manifest. The commit shape is pinned: ``begin_change`` records only a full
    ``rev-parse`` sha, so legitimate restores can never trip it.
    """
    snapshot = record.get("checkout")
    if snapshot is None:
        return
    if not isinstance(snapshot, dict):
        _refuse(record, snapshot, "checkout section is not a mapping")
    commit = str(snapshot.get("commit") or "")
    if not commit:
        return  # _guard_downgrade/_restore_checkout skip an empty commit
    if not _CHECKOUT_COMMIT_RE.match(commit):
        _refuse(record, commit, "checkout commit is not a 7-40 char hex sha")
    try:
        _checkout_dir(snapshot, home).resolve().relative_to(home.resolve())
    except ValueError:
        _refuse(record, snapshot.get("path"), "checkout path resolves outside the home")


# ── downgrade guard (the guard's probe, imported — never re-implemented) ─────

def _guard_downgrade(record: dict, home: Path, git_cmd: Optional[list[str]], steps: list[dict]) -> None:
    snapshot = record.get("checkout") or {}
    commit = str(snapshot.get("commit") or "")
    if not commit:
        return  # nothing to move back
    checkout = _checkout_dir(snapshot, home)
    if mf.git_out(checkout, "rev-parse", "HEAD") == commit:
        steps.append(_step("checkout", True, f"already at {commit[:12]}"))
        return
    # Late module import: tests monkeypatch ``update_downgrade_guard.downgrade_refusal``
    # on the guard module, and so does any future lane wrapping this call.
    from hermes_cli import update_downgrade_guard

    refusal = update_downgrade_guard.downgrade_refusal(
        (git_cmd or [mf.git_bin()]), checkout, commit, home=home)
    if refusal:
        steps.append(_step("downgrade-guard", False, "refused"))
        raise RestoreRefusedError(refusal)
    steps.append(_step("downgrade-guard", True, "target is a safe move for the runtime ledgers"))


# ── the parts ─────────────────────────────────────────────────────────────────

def _restore_config_files(home: Path, checkpoint: Path, record: dict, steps: list[dict]) -> None:
    for entry in record.get("config_files") or []:
        target = home / str(entry["path"])
        if entry.get("absent"):
            try:
                existed = target.is_file() or target.is_symlink()
                target.unlink(missing_ok=True)
                steps.append(_step(f"config:{entry['path']}", True,
                                   "removed (absent at checkpoint)" if existed else "still absent"))
            except OSError as exc:
                steps.append(_step(f"config:{entry['path']}", False, str(exc)))
            continue
        source = _entry_source(home, checkpoint, entry)
        if source is None:
            steps.append(_step(f"config:{entry['path']}", False, "recorded copy/backup is missing"))
            continue
        try:
            data = source.read_bytes()
        except OSError as exc:
            steps.append(_step(f"config:{entry['path']}", False, str(exc)))
            continue
        if sha256(data).hexdigest() != entry.get("sha256"):
            steps.append(_step(f"config:{entry['path']}", False, "sha256 mismatch — refusing to write"))
            continue
        _apply_bytes(target, data, entry, steps)


def _entry_source(home: Path, checkpoint: Path, entry: dict) -> Optional[Path]:
    if entry.get("copy"):
        return checkpoint / str(entry["copy"])
    if entry.get("backup"):
        return home / str(entry["backup"])
    return None


def _apply_bytes(target: Path, data: bytes, entry: dict, steps: list[dict]) -> None:
    from pm.filesystem import durable_write_bytes

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        durable_write_bytes(target, data)
        steps.append(_step(f"config:{entry['path']}", True, "restored"))
    except OSError as exc:
        steps.append(_step(f"config:{entry['path']}", False, str(exc)))


def _restore_plugin_metadata(home: Path, checkpoint: Path, record: dict, steps: list[dict]) -> None:
    entry = record.get("plugin_metadata") or {}
    target = home / mf.PLUGIN_METADATA_REL
    if not entry.get("present"):
        # The change CREATED the metadata file; its previous state was absence.
        try:
            target.unlink(missing_ok=True)
            steps.append(_step("plugin-metadata", True, "removed (absent at checkpoint)"))
        except OSError as exc:
            steps.append(_step("plugin-metadata", False, str(exc)))
        return
    source = checkpoint / str(entry.get("copy") or "")
    try:
        data = source.read_bytes()
    except OSError as exc:
        steps.append(_step("plugin-metadata", False, str(exc)))
        return
    if sha256(data).hexdigest() != entry.get("sha256"):
        steps.append(_step("plugin-metadata", False, "sha256 mismatch — refusing to write"))
        return
    from pm.filesystem import durable_write_bytes

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        durable_write_bytes(target, data)  # verbatim bytes: no json re-encode
        steps.append(_step("plugin-metadata", True, "restored verbatim"))
    except OSError as exc:
        steps.append(_step("plugin-metadata", False, str(exc)))


def _restore_plugin_dirs(home: Path, checkpoint: Path, record: dict, steps: list[dict]) -> None:
    import shutil

    for entry in record.get("plugin_dirs") or []:
        name = f"plugin-dir:{entry['path']}"
        target = home / str(entry["path"])
        if entry.get("absent"):
            try:
                if target.is_dir():
                    shutil.rmtree(target)
                steps.append(_step(name, True, "removed (absent at checkpoint)"))
            except OSError as exc:
                steps.append(_step(name, False, str(exc)))
            continue
        source = checkpoint / str(entry.get("copy") or "")
        if not source.is_dir():
            steps.append(_step(name, False, "recorded copy is missing"))
            continue
        staging = target.parent / f".rollback-{target.name}.new"
        backup = target.parent / f".rollback-{target.name}.old"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(staging, ignore_errors=True)
            shutil.copytree(source, staging, symlinks=True)
            shutil.rmtree(backup, ignore_errors=True)
            if target.exists() or target.is_symlink():
                target.replace(backup)
            staging.replace(target)
            shutil.rmtree(backup, ignore_errors=True)
            steps.append(_step(name, True, "restored"))
        except OSError as exc:
            steps.append(_step(name, False, str(exc)))


def _restore_checkout(record: dict, home: Path, git_cmd: Optional[list[str]],
                      steps: list[dict]) -> None:
    snapshot = record.get("checkout") or {}
    commit = str(snapshot.get("commit") or "")
    if not commit:
        return
    if any(s["name"] == "checkout" for s in steps):
        return  # the guard step already recorded "already at <commit>"
    checkout = _checkout_dir(snapshot, home)
    current_ref = mf.git_out(checkout, "rev-parse", "--abbrev-ref", "HEAD")
    # Same branch (the deploy fast-forwards ``main``): rewind the branch pointer.
    # Different/detached ref: force-checkout the commit (dirty tree included).
    if snapshot.get("ref") and snapshot["ref"] != "HEAD" and current_ref == snapshot["ref"]:
        args = ["reset", "--hard", commit]
    else:
        args = ["checkout", "--force", commit]
    argv = (git_cmd or [mf.git_bin()]) + [*args]
    try:
        cp = subprocess.run(argv, cwd=str(checkout), capture_output=True, text=True, encoding="utf-8",
                            errors="replace", check=False, stdin=subprocess.DEVNULL,
                            timeout=_GIT_RESTORE_TIMEOUT)
        ok = cp.returncode == 0
        detail = f"{' '.join(args[:2])} -> {commit[:12]}" if ok else (cp.stderr or "").strip()[:400]
    except (OSError, subprocess.SubprocessError) as exc:
        ok, detail = False, str(exc)
    steps.append(_step("checkout", ok, detail))


def _restart_gateway(steps: list[dict], *, profile: Optional[str], interrupt: bool,
                     runner: Optional[Callable[[list[str]], int]]) -> bool:
    """Hand the restart to ``hermes gateway restart`` — its own lifecycle guards
    (live-session refusal / ``-y/--yes/--interrupt``) run there, unbypassed."""
    argv = [sys.executable, "-m", "hermes_cli.main"]
    if profile:
        argv += ["-p", str(profile)]
    argv += ["gateway", "restart"]
    if interrupt:
        argv.append("--interrupt")
    try:
        rc = (runner or _spawn_restart)(argv)
        ok = rc == 0
    except OSError as exc:
        ok, rc = False, str(exc)
    steps.append(_step("restart", ok, f"gateway restart rc={rc}"))
    return ok


def _spawn_restart(argv: list[str]) -> int:
    """Run the guarded restart verb, attached to the operator's terminal so the
    live-session prompt can actually be answered."""
    try:
        cp = subprocess.run(argv, check=False, text=True, encoding="utf-8", errors="replace",
                            timeout=900)
    except subprocess.TimeoutExpired:
        return -1
    return cp.returncode


# ── receipts / steps ──────────────────────────────────────────────────────────

def _step(name: str, ok: bool, detail: str) -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail}


def _receipt(record: dict, outcome: str, steps: list[dict]) -> None:
    write_receipt(kind="restore", change_id=str(record.get("change_id")),
                  actor=str(record.get("actor", "")), command=str(record.get("command", "")),
                  outcome=outcome, steps=steps)
