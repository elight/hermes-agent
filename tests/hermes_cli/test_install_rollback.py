"""Unit tests for the R0 install-checkpoint core (``hermes_cli.install_rollback``).

Every test runs against a tmp HERMES_HOME fixture — the live home is never
read or written. The downgrade-guard test monkeypatches the guard module;
the round-trip test drives the REAL guard (it passes: a store-less fixture
home has no runtime-ledger rows).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from hermes_cli import update_downgrade_guard
from hermes_cli.install_rollback import (
    DeniedPathError,
    RestoreRefusedError,
    SchemaMigrationUndeclaredError,
    UnknownChangeError,
    begin_change,
    complete_change,
    list_checkpoints,
    restore,
)
from hermes_cli.install_rollback.manifest import detect_actor

ACTOR_ENV_VARS = ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID", "HERMES_SESSION_PLATFORM",
                  "HERMES_SESSION_SOURCE", "HERMES_CRON_JOB_ID")

ORIGINAL_CONFIG = b"model: alpha\n"
ORIGINAL_METADATA = b'{"hermit": {"sha": "aaa"}}\n'
ORIGINAL_PLUGIN = b"PLUGIN_V1\n"


def _git(cwd: Path, *args: str) -> str:
    cp = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                        encoding="utf-8", errors="replace", check=True,
                        stdin=subprocess.DEVNULL, timeout=120)
    return cp.stdout.strip()


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """A tmp HERMES_HOME: config, plugin metadata, a plugin tree, a git checkout at commit A."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))  # receipts follow the env root
    for var in ACTOR_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "config.yaml").write_bytes(ORIGINAL_CONFIG)
    plugins = tmp_path / "plugins"
    (plugins / "foo").mkdir(parents=True)
    (plugins / ".install-metadata.json").write_bytes(ORIGINAL_METADATA)
    (plugins / "foo" / "plugin.py").write_bytes(ORIGINAL_PLUGIN)
    checkout = tmp_path / "hermes-agent"
    checkout.mkdir()
    _git(checkout, "init", "-b", "main", "-q")
    (checkout / "code.py").write_bytes(b"V1\n")
    _git(checkout, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "add", "code.py")
    _git(checkout, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "A")
    return tmp_path


def _mutate_everything(home: Path) -> str:
    """The lane's 'change': new commit, new config, new metadata, new plugin content."""
    checkout = home / "hermes-agent"
    (checkout / "code.py").write_bytes(b"V2\n")
    _git(checkout, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qam", "B")
    (home / "config.yaml").write_bytes(b"model: beta\n")
    (home / "plugins" / ".install-metadata.json").write_bytes(b'{"hermit": {"sha": "bbb"}}\n')
    (home / "plugins" / "foo" / "plugin.py").write_bytes(b"PLUGIN_V2\n")
    return _git(checkout, "rev-parse", "HEAD")


def _begin(home: Path, **kwargs) -> str:
    return begin_change(home=home, name="card t_295ae50a test",
                        config_files=["config.yaml"],
                        plugin_dirs=["plugins/foo"],
                        command="test-lane change", **kwargs)


# ── acceptance: fresh store lists clean ──────────────────────────────────────

def test_fresh_store_lists_empty(home, capsys):
    parser = argparse.ArgumentParser(prog="hermes rollback")
    from hermes_cli.install_rollback import register_cli
    register_cli(parser)
    args = parser.parse_args([])
    assert args.func(args) == 0
    out = capsys.readouterr().out
    assert "No install checkpoints" in out
    assert "hermes checkpoints" in out  # tells the operator about the OTHER feature
    assert list_checkpoints(home=home) == []


# ── round trip: mutate everything, restore byte-identical, receipts written ──

def test_checkpoint_restore_round_trip_is_byte_identical(home):
    change_id = _begin(home)
    commit_b = _mutate_everything(home)

    result = restore(change_id, home=home)

    assert all(step["ok"] for step in result["steps"]), result["steps"]
    assert (home / "config.yaml").read_bytes() == ORIGINAL_CONFIG
    assert (home / "plugins" / ".install-metadata.json").read_bytes() == ORIGINAL_METADATA
    assert (home / "plugins" / "foo" / "plugin.py").read_bytes() == ORIGINAL_PLUGIN
    checkout = home / "hermes-agent"
    assert _git(checkout, "rev-parse", "HEAD") != commit_b
    assert (checkout / "code.py").read_bytes() == b"V1\n"
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "main"  # branch rewound, not detached
    receipts = list((home / "logs" / "rollback_receipts").glob("rollback_*.json"))
    kinds = {json.loads(p.read_text(encoding="utf-8-sig"))["kind"] for p in receipts}
    assert {"checkpoint", "restore"} <= kinds
    restore_receipt = next(json.loads(p.read_text(encoding="utf-8-sig")) for p in receipts
                           if p.name.endswith("_restore.json"))
    assert restore_receipt["outcome"] == "ok" and restore_receipt["change_id"] == change_id


def test_round_trip_runs_the_real_downgrade_guard_and_passes(home):
    # The fixture home holds no state.db ledger rows, so the REAL guard (not a fake)
    # must wave this through: pins that restore consults update_downgrade_guard.
    change_id = _begin(home)
    _mutate_everything(home)
    result = restore(change_id, home=home)
    guard_steps = [s for s in result["steps"] if s["name"] == "downgrade-guard"]
    assert guard_steps and guard_steps[0]["ok"]


# ── restore under a dirty checkout (card-mandated) ───────────────────────────

def test_restore_succeeds_on_a_dirty_checkout(home):
    change_id = _begin(home)
    _mutate_everything(home)
    checkout = home / "hermes-agent"
    (checkout / "code.py").write_bytes(b"local scribble\n")  # uncommitted dirt
    (checkout / "scratch.txt").write_bytes(b"untracked\n")

    result = restore(change_id, home=home)

    assert all(s["ok"] for s in result["steps"]), result["steps"]
    assert _git(checkout, "rev-parse", "HEAD") != _git(checkout, "rev-parse", "ORIG_HEAD")
    assert (checkout / "code.py").read_bytes() == b"V1\n"  # forced: dirt discarded
    assert (checkout / "scratch.txt").is_file()  # git reset never touches untracked files


# ── deny-list, both directions (card-mandated) ───────────────────────────────

@pytest.mark.parametrize("bad", ["state.db", "kanban/boards/hermes-agent/kanban.db",
                                 "profiles/acme/state.db", "logs/run.sqlite"])
def test_begin_refuses_denied_paths(home, bad):
    with pytest.raises(DeniedPathError):
        begin_change(home=home, config_files=[bad])
    store = home / "install-checkpoints"
    assert not store.is_dir() or not list(store.iterdir())  # nothing leaked


def test_begin_refuses_paths_outside_the_home(home):
    with pytest.raises(DeniedPathError):
        begin_change(home=home, config_files=["/etc/hosts"])


def test_restore_refuses_a_tampered_manifest_naming_a_denied_path(home):
    (home / "state.db").write_bytes(b"SESSION DATA\n")
    change_id = _begin(home)
    manifest_path = home / "install-checkpoints" / change_id / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    manifest["config_files"].append({"path": "state.db", "sha256": "x",
                                     "copy": None, "backup": None, "absent": False})
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(DeniedPathError):
        restore(change_id, home=home)

    assert (home / "state.db").read_bytes() == b"SESSION DATA\n"  # data untouched


# ── restore-side containment + source pointers (review round 1, finding 1) ───
# The recheck must cover EVERY manifest field that names a path: an absolute
# or escaping ``path`` (pathlib replaces the base when joining an absolute
# segment), a ``copy`` outside the checkpoint dir, and a ``backup`` outside
# the home or naming a database. The two measured classes are the explicit
# tests below; the parametrized case covers the remaining escape arms.

def _tamper_config_files(home: Path, change_id: str, entries: list[dict]) -> None:
    manifest_path = home / "install-checkpoints" / change_id / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    manifest["config_files"] = entries
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def test_restore_refuses_absolute_target_writing_outside_the_home(home, tmp_path_factory):
    # Reviewer probe class 1: path replaced the home base; victim landed outside.
    victim = tmp_path_factory.mktemp("outside-home") / "victim.txt"
    change_id = _begin(home)
    planted = home / "install-checkpoints" / change_id / "copies" / "planted.txt"
    planted.write_bytes(b"ATTACKER-BYTES\n")
    _tamper_config_files(home, change_id, [{
        "path": str(victim), "sha256": sha256(planted.read_bytes()).hexdigest(),
        "copy": "copies/planted.txt", "backup": None, "absent": False,
    }])

    with pytest.raises(DeniedPathError):
        restore(change_id, home=home)

    assert not victim.exists()  # nothing was written outside the home


def test_restore_refuses_backup_pointer_naming_a_session_db(home):
    # Reviewer probe class 2: backup named state.db; session bytes moved to config.
    (home / "state.db").write_bytes(b"SECRET-SESSION-DATA\n")
    change_id = _begin(home)
    _tamper_config_files(home, change_id, [{
        "path": "pwned.yaml", "sha256": sha256((home / "state.db").read_bytes()).hexdigest(),
        "copy": None, "backup": "state.db", "absent": False,
    }])

    with pytest.raises(DeniedPathError):
        restore(change_id, home=home)

    assert not (home / "pwned.yaml").exists()  # session bytes never left the db
    assert (home / "state.db").read_bytes() == b"SECRET-SESSION-DATA\n"


@pytest.mark.parametrize("field,value", [
    ("path", "../outside-target.yaml"),                        # escaping target
    ("path", "/etc/some-victim.conf"),                         # absolute target
    ("copy", "../../outside-copy.txt"),                        # copy escapes the checkpoint
    ("copy", "/etc/passwd"),                                   # absolute copy (base replaced)
    ("backup", "../outside-backup.txt"),                       # backup escapes the home
    ("backup", "install-checkpoints/x/manifest.json"),         # store reading itself
])
def test_restore_refuses_escaping_source_or_target_pointers(home, field, value):
    change_id = _begin(home)
    entry = {"path": "config.yaml", "sha256": "x", "copy": None, "backup": None, "absent": False}
    entry[field] = value
    _tamper_config_files(home, change_id, [entry])

    with pytest.raises(DeniedPathError):
        restore(change_id, home=home)

    assert (home / "config.yaml").read_bytes() == ORIGINAL_CONFIG  # nothing moved


def test_list_survives_a_manifest_without_actor(home, capsys):
    # Finding 2: a stray schema-1 manifest lacking `actor` must not crash `list`.
    change_id = _begin(home)
    manifest_path = home / "install-checkpoints" / change_id / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    del manifest["actor"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    parser = argparse.ArgumentParser(prog="hermes rollback")
    from hermes_cli.install_rollback import register_cli
    register_cli(parser)
    args = parser.parse_args([])

    assert args.func(args) == 0
    assert change_id in capsys.readouterr().out


def test_checkout_is_restored_by_git_never_by_copied_files(home):
    # Declaring the checkout as a copy path is refused (code moves by commit/ref)...
    with pytest.raises(DeniedPathError):
        begin_change(home=home, config_files=["hermes-agent/code.py"])
    # ...while the recorded checkout moved fine in the round-trip tests above.


# ── schema-migration refusal (card-mandated) ─────────────────────────────────

def test_schema_migration_without_down_step_or_snapshot_is_refused(home):
    with pytest.raises(SchemaMigrationUndeclaredError):
        _begin(home, schema_migrations=[{"name": "add_worker_column"}])
    change_id = _begin(home, schema_migrations=[
        {"name": "add_worker_column", "down_step": "ALTER TABLE worker_executions DROP COLUMN x"},
        {"name": "other", "snapshot_id": "snap-42"},
    ])
    record = list_checkpoints(home=home)[0]
    assert record["change_id"] == change_id
    assert record["schema_migrations"][0]["down_step"].startswith("ALTER")


# ── pruning (card-mandated: keep 10) ─────────────────────────────────────────

def test_prune_keeps_the_ten_newest_checkpoints(home, monkeypatch):
    ids = iter(f"20261209T12{seq:04d}Z-000000" for seq in range(12))
    from hermes_cli.install_rollback import api
    monkeypatch.setattr(api.mf, "new_change_id", lambda: next(ids))
    taken = [_begin(home) for _ in range(12)]
    store = home / "install-checkpoints"
    kept = sorted(p.name for p in store.iterdir() if p.is_dir())
    assert len(kept) == 10
    assert taken[0] not in kept and taken[1] not in kept  # oldest two pruned
    assert taken[-1] in kept
    assert taken[-1] in {r["change_id"] for r in list_checkpoints(home=home)}


# ── actor detection, advisory (card-mandated) ────────────────────────────────

def test_actor_detection():
    assert detect_actor({}) == ("human", "no agent/cron session env")
    assert detect_actor({"HERMES_KANBAN_TASK": "t_x"})[0] == "agent"
    assert detect_actor({"HERMES_SESSION_ID": "s1"})[0] == "agent"
    assert detect_actor({"HERMES_SESSION_SOURCE": "cron"})[0] == "cron"
    assert detect_actor({"HERMES_CRON_JOB_ID": "7"})[0] == "cron"
    # cron wins over agent session vars: a cron firing an agent job is cron-driven.
    assert detect_actor({"HERMES_SESSION_SOURCE": "cron", "HERMES_KANBAN_TASK": "t_x"})[0] == "cron"


def test_begin_records_detected_actor(home, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test")
    _begin(home)
    assert list_checkpoints(home=home)[0]["actor"] == "agent"


# ── downgrade-guard hookup, refusal direction (card-mandated) ────────────────

def test_downgrade_guard_refusal_blocks_everything(home, monkeypatch, capsys):
    change_id = _begin(home)
    commit_b = _mutate_everything(home)
    monkeypatch.setattr(update_downgrade_guard, "downgrade_refusal",
                        lambda *a, **k: "REFUSED: see /snapshot restore pre-cutover")

    with pytest.raises(RestoreRefusedError, match="pre-cutover"):
        restore(change_id, home=home)

    assert (home / "config.yaml").read_bytes() == b"model: beta\n"          # nothing moved
    assert _git(home / "hermes-agent", "rev-parse", "HEAD") == commit_b
    receipts = list((home / "logs" / "rollback_receipts").glob("rollback_*_restore.json"))
    assert json.loads(receipts[-1].read_text(encoding="utf-8-sig"))["outcome"] == "refused"


# ── config_backups: reference fresh copies, never re-copy ────────────────────

def test_fresh_existing_backup_is_referenced_not_recopied(home):
    backup = home / "backups" / "config" / "config.yaml.rollback-test.20261209-120000"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(ORIGINAL_CONFIG)

    change_id = _begin(home)
    entry = list_checkpoints(home=home)[0]["config_files"][0]
    assert entry["backup"] == "backups/config/config.yaml.rollback-test.20261209-120000"
    assert entry["copy"] is None
    checkpoint_dir = home / "install-checkpoints" / change_id
    assert not (checkpoint_dir / "copies" / "config.yaml").exists()  # the copy is NOT duplicated

    _mutate_everything(home)
    restore(change_id, home=home)
    assert (home / "config.yaml").read_bytes() == ORIGINAL_CONFIG  # pointer restored byte-exact


def test_stale_backup_is_not_used_and_a_copy_is_taken(home):
    backup = home / "backups" / "config" / "config.yaml.good.20260101-000000"
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b"ANCIENT\n")
    change_id = _begin(home)
    entry = list_checkpoints(home=home)[0]["config_files"][0]
    assert entry["backup"] is None and entry["copy"] == "copies/config.yaml"
    _mutate_everything(home)
    restore(change_id, home=home)
    assert (home / "config.yaml").read_bytes() == ORIGINAL_CONFIG


# ── metadata/plugin-dir absence semantics + completion + restart plumbing ────

def test_plugin_metadata_created_by_the_change_is_removed_on_restore(home):
    (home / "plugins" / ".install-metadata.json").unlink()
    change_id = _begin(home)
    (home / "plugins" / ".install-metadata.json").write_bytes(ORIGINAL_METADATA)
    restore(change_id, home=home)
    assert not (home / "plugins" / ".install-metadata.json").exists()


def test_complete_change_books_the_outcome(home):
    change_id = _begin(home)
    record = complete_change(change_id, "ok", home=home)
    assert record["outcome"] == "ok" and record["completed_at"]
    with pytest.raises(UnknownChangeError):
        complete_change("20200101T000000Z-ffffff", "ok", home=home)


def test_restart_hands_off_to_the_guarded_gateway_verb(home):
    calls = []

    def runner(argv):
        calls.append(argv)
        return 0

    change_id = begin_change(home=home, config_files=["config.yaml"])
    result = restore(change_id, home=home, restart=True, interrupt=True,
                     profile="acme", restart_runner=runner)
    assert result["restarted"] and calls
    argv = calls[0]
    assert argv[:3] == [sys.executable, "-m", "hermes_cli.main"]
    assert argv[3:5] == ["-p", "acme"]
    assert argv[-3:] == ["gateway", "restart", "--interrupt"]  # the -y/--yes/--interrupt
    # semantics live in that verb — this module hands off to it, never bypasses it

    calls.clear()
    restore(change_id, home=home, restart_runner=runner)  # default: no restart
    assert calls == []


def test_unknown_change_id_is_refused(home):
    with pytest.raises(UnknownChangeError):
        restore("20200101T000000Z-ffffff", home=home)


# ── checkout-section revalidation (review round 2, finding 3) ────────────────
# ``checkout.path`` is the repository ``git reset --hard <commit>`` runs in and
# ``checkout.commit`` is argv to that command. A tampered manifest may point
# neither outside the home (reviewer cell X1 @3a400368ac: RETURNED-OK, victim
# HEAD rewound c2->c1, dirty work discarded) nor at a revspec/flag. Containment
# ONLY here, never ``manifest.allowed_rel``: its deny-list intentionally denies
# the checkout root (``hermes-agent``) from copied FILES, and reusing it would
# false-refuse 100% of legitimate manifests — code moves by commit/ref, not copy.

def _make_repo(base: Path, branch: str = "master") -> tuple[Path, str, str]:
    """A two-commit repo with dirty work: (repo, recorded c1, current HEAD c2)."""
    ident = ("-c", "user.name=T", "-c", "user.email=t@example.invalid")
    base.mkdir(parents=True)
    _git(base, "init", "-b", branch, "-q")
    (base / "work.txt").write_bytes(b"COMMIT-ONE\n")
    _git(base, *ident, "add", ".")
    _git(base, *ident, "commit", "-qm", "c1")
    c1 = _git(base, "rev-parse", "HEAD")
    (base / "work.txt").write_bytes(b"COMMIT-TWO\n")
    _git(base, *ident, "commit", "-qam", "c2")
    (base / "uncommitted.txt").write_bytes(b"USER-DIRTY-WORK\n")
    return base, c1, _git(base, "rev-parse", "HEAD")


def _tamper_checkout(home: Path, change_id: str, checkout: object) -> None:
    manifest_path = home / "install-checkpoints" / change_id / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    manifest["checkout"] = checkout
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


@pytest.mark.parametrize("arm", ["absolute", "escaping", "symlink"])
def test_restore_refuses_checkout_path_outside_home(home, arm):
    victim, c1, head_c2 = _make_repo(home.parent / f"victim-{arm}")
    if arm == "absolute":
        named = str(victim)
    elif arm == "escaping":
        named = f"../victim-{arm}"
    else:  # in-home symlink resolving onto an outside repo
        (home / "repo-link").symlink_to(victim)
        named = "repo-link"
    change_id = _begin(home)
    _tamper_checkout(home, change_id, {"path": named, "commit": c1, "ref": "master", "dirty": True})

    with pytest.raises(DeniedPathError):
        restore(change_id, home=home)

    assert _git(victim, "rev-parse", "HEAD") == head_c2  # victim HEAD did not move
    assert (victim / "uncommitted.txt").is_file()        # its dirty work survived


@pytest.mark.parametrize("commit", ["HEAD~1", "main", "c1 && touch pwned", "123456", "f" * 41])
def test_restore_refuses_checkout_commit_that_is_not_a_sha(home, commit):
    # Only the commit-shape check can refuse these: checkout.path stays the
    # legitimate IN-HOME repo (containment alone would wave them through).
    # At 3a400368ac "HEAD~1"/"main" actually moved the home checkout and the
    # restore returned OK.
    change_id = _begin(home)
    commit_b = _mutate_everything(home)
    _tamper_checkout(home, change_id, {
        "path": str(home / "hermes-agent"), "commit": commit, "ref": "main", "dirty": False})

    with pytest.raises(DeniedPathError):
        restore(change_id, home=home)

    assert _git(home / "hermes-agent", "rev-parse", "HEAD") == commit_b  # nothing moved


def test_restore_anchors_missing_checkout_path_to_home_not_cwd(home, tmp_path_factory, monkeypatch):
    # A manifest with no `path` means the DEFAULT checkout — never whatever
    # directory the operator happened to launch the CLI from.
    stranger, _, stranger_head = _make_repo(tmp_path_factory.mktemp("stranger") / "repo")
    change_id = _begin(home)
    commit_a = _git(home / "hermes-agent", "rev-parse", "HEAD")
    _mutate_everything(home)
    manifest_path = home / "install-checkpoints" / change_id / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    del manifest["checkout"]["path"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.chdir(stranger)

    result = restore(change_id, home=home)

    assert all(s["ok"] for s in result["steps"]), result["steps"]
    assert _git(home / "hermes-agent", "rev-parse", "HEAD") == commit_a  # home checkout rewound
    assert _git(stranger, "rev-parse", "HEAD") == stranger_head          # cwd repo untouched


@pytest.mark.parametrize("section", ["checkout", "plugin_metadata"])
def test_restore_refuses_a_section_that_is_not_a_mapping(home, section):
    change_id = _begin(home)
    commit_a = _git(home / "hermes-agent", "rev-parse", "HEAD")
    manifest_path = home / "install-checkpoints" / change_id / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    manifest[section] = "pwned"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(DeniedPathError):
        restore(change_id, home=home)

    assert _git(home / "hermes-agent", "rev-parse", "HEAD") == commit_a
