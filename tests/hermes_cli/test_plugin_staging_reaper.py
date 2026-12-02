"""Plugin staging dirs orphaned by killed install/update/repin runs are reaped.

``tempfile.TemporaryDirectory`` cleans up only on normal exit, so a SIGKILLed clone leaves a
200MB+ ``.install-*`` / ``.update-*`` / ``.repin-preview-*`` beside the plugins it staged for.
The boot path reaps stale ones on every start; a staging operation reaps stale siblings before
creating its own. Installer artifacts sharing a prefix (``.install-metadata.json``,
``.update-incomplete``) must survive every sweep.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from hermes_cli import boot_bootstrap, plugin_identity, post_update, profiles
from hermes_cli.plugins_staging import reap_stale_plugin_staging, staging_directory

STALE = 48 * 3600  # older than the 24h threshold the reaper ships with


def _aged(path: Path, age: int = STALE) -> Path:
    """A directory that stopped being touched *age* seconds ago (a killed run's clone)."""
    path.mkdir(parents=True)
    (path / "clone").mkdir()
    (path / "clone" / "payload.txt").write_text("x" * 1024, encoding="utf-8")
    stamp = time.time() - age
    os.utime(path / "clone" / "payload.txt", (stamp, stamp))
    os.utime(path / "clone", (stamp, stamp))
    os.utime(path, (stamp, stamp))
    return path


@pytest.fixture
def plugins(tmp_path):
    root = tmp_path / "plugins"
    root.mkdir()
    return root


def test_stale_staging_dirs_of_every_prefix_are_reaped(plugins):
    stale = [
        _aged(plugins / ".update-tvm6sc1m"),
        _aged(plugins / ".install-yjgmhynm"),
        _aged(plugins / ".repin-preview-q316kgiy"),
        _aged(plugins / "memory" / ".update-ab12cd34"),  # nested plugins stage in their category
    ]
    live = plugins / ".update-fresh000"
    live.mkdir()
    live_payload = live / "clone"
    live_payload.mkdir()
    (live_payload / "payload.txt").write_text("still cloning", encoding="utf-8")

    result = reap_stale_plugin_staging(plugins)

    assert result["reaped"] == len(stale)
    assert result["bytes"] >= len(stale) * 1024
    assert not [p for p in stale if p.exists()], "every stale prefix died, live sibling kept"
    assert live.exists()
    assert (plugins / "memory").exists(), "a category dir is not itself staging"


def test_installer_artifacts_and_markers_never_die(plugins):
    """A prefix match is not enough: the name must be the full tempfile grammar."""
    (plugins / ".install-metadata.json").write_text("{}")
    (plugins / ".install-metadata.json.lock").write_text("")
    (plugins / ".update-incomplete").write_text("")  # a recovery marker, and a file regardless
    _aged(plugins / ".update-incomplete-marker")  # suffix is not tempfile's 8 chars
    _aged(plugins / ".install-stamp-dir")  # mkstemp's shape, not TemporaryDirectory's
    _aged(plugins / "real-one")  # a plugin tree
    _aged(plugins / ".repin-preview-ABCDEFGH")  # uppercase: never in tempfile's suffix alphabet

    result = reap_stale_plugin_staging(plugins)

    assert result["reaped"] == 0
    assert all((plugins / name).exists() for name in
               (".install-metadata.json", ".install-metadata.json.lock", ".update-incomplete",
                ".update-incomplete-marker", ".install-stamp-dir", "real-one",
                ".repin-preview-ABCDEFGH"))


def test_a_symlink_named_like_staging_survives(plugins, tmp_path):
    outside = tmp_path / "not-staging"
    outside.mkdir()
    (outside / "keep.txt").write_text("not mine to delete", encoding="utf-8")
    link = plugins / ".update-link000"
    link.symlink_to(outside, target_is_directory=True)
    stamp = time.time() - STALE
    os.utime(link, (stamp, stamp), follow_symlinks=False)

    assert reap_stale_plugin_staging(plugins)["reaped"] == 0
    assert link.is_symlink() and (outside / "keep.txt").exists()


def test_staging_inside_a_plugin_tree_is_not_staging(plugins):
    """A manifest-bearing directory is a plugin, never a category: what sits inside it is the
    plugin's own data and belongs to no sweep."""
    tree = _aged(plugins / "real-one")
    inside = tree / ".update-ab12cd34"
    inside.mkdir()
    (plugins / "real-one" / "plugin.json").write_text(json.dumps({"name": "real-one"}), encoding="utf-8")

    assert reap_stale_plugin_staging(plugins)["reaped"] == 0
    assert inside.exists()


def _manifest_tree(root: Path, dir_name: str, subdir: str | None = None, name: str = "") -> Path:
    """A directory holding a portable manifest, as discovery finds plugins."""
    tree = root / dir_name / subdir if subdir else root / dir_name
    tree.mkdir(parents=True)
    (tree / "plugin.json").write_text(json.dumps({"name": name or dir_name}), encoding="utf-8")
    return tree


def test_discovery_skips_a_repin_preview_dir(plugins):
    """A preview clone carries the plugin's real manifest, so discovery reads it as a plugin
    unless the staging prefix skips it — the same leak that wastes disk also loads a ghost."""
    _manifest_tree(plugins, ".repin-preview-q316kgiy", "plugin", name="hindsight")
    _manifest_tree(plugins, "real-one")

    trees = plugin_identity.installed_trees(plugins)

    assert any(tree.name == "real-one" for tree in trees), "the control plugin loads"
    ghosts = [tree for tree in trees if ".repin-preview-" in str(tree.relative_to(plugins))]
    assert not ghosts, f"the preview clone loaded as a plugin: {sorted(str(t) for t in ghosts)}"


def test_profile_clone_does_not_copy_a_repin_preview_dir(tmp_path):
    """A profile cloned while a repin preview leaked copied the clone along — bones proved it."""
    source = tmp_path / "source-profile"
    source_plugins = source / "plugins"
    source_plugins.mkdir(parents=True)
    (source_plugins / ".install-metadata.json").write_text("{}", encoding="utf-8")
    for name in (".install-aaaaaaaa", ".update-bbbbbbbb", ".repin-preview-cccccccc"):
        (source_plugins / name).mkdir()
    inner = source_plugins / "real-one"
    inner.mkdir()
    (inner / ".update-dddddddd").mkdir()  # staging-named data inside a plugin tree is the plugin's

    ignore = profiles._clone_plugins_ignore(source_plugins)
    root_names = sorted(os.listdir(source_plugins))
    ignored = ignore(str(source_plugins), root_names)

    assert {".install-aaaaaaaa", ".update-bbbbbbbb", ".repin-preview-cccccccc"} <= ignored
    assert ".install-metadata.json" not in ignored, "the catalog install record travels"
    assert ".update-dddddddd" not in ignore(str(inner), sorted(os.listdir(inner)))


def test_staging_directory_reaps_stale_siblings_before_opening(plugins):
    _aged(plugins / ".update-tvm6sc1m")
    _aged(plugins / ".repin-preview-q316kgiy")

    with staging_directory(".update-", plugins) as tmp:
        assert Path(tmp).parent == plugins
        assert Path(tmp).name.startswith(".update-")
        assert not (plugins / ".update-tvm6sc1m").exists()
        assert not (plugins / ".repin-preview-q316kgiy").exists()

    assert not Path(tmp).exists(), "the normal-exit cleanup still belongs to TemporaryDirectory"


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes = tmp_path / ".hermes"
    hermes.mkdir()
    (hermes / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    return hermes


def test_the_home_step_reaps_the_active_home(home):
    plugins = home / "plugins"
    plugins.mkdir()
    _aged(plugins / ".update-tvm6sc1m")
    _aged(plugins / ".repin-preview-q316kgiy")

    result = post_update.step_reap_plugin_staging()

    assert result["ok"] is True and result["reaped"] == 2
    assert not (plugins / ".update-tvm6sc1m").exists()
    assert not (plugins / ".repin-preview-q316kgiy").exists()
    step_names = [name for name, _ in post_update.BOOT_HOME_STEPS]
    assert "reap_plugin_staging" in step_names, "boot must reach the step"


def test_a_settled_revision_still_reaps_on_every_start(home, tmp_path, monkeypatch):
    ran = {"reap": 0, "other": 0}

    def reap():
        ran["reap"] += 1
        return {"ok": True, "reaped": 0}

    def other():
        ran["other"] += 1
        return {"ok": True}

    tree = tmp_path / "payload"
    tree.mkdir()
    (tree / "install-stamp.json").write_text(
        json.dumps({"commit": "aaaa1111", "payload": "full", "updateMechanism": "electron-updater"}),
        encoding="utf-8")
    monkeypatch.setattr(post_update, "BOOT_HOME_STEPS",
                        (("other_step", other), ("reap_plugin_staging", reap)))

    boot_bootstrap.run_boot_bootstrap(tree)  # first start of the revision: every step once
    record = boot_bootstrap.record_path(tree).read_bytes()
    boot_bootstrap.run_boot_bootstrap(tree)
    boot_bootstrap.run_boot_bootstrap(tree)

    assert ran == {"reap": 3, "other": 1}, "the reaper runs on every start; other steps stay per-revision"
    assert boot_bootstrap.record_path(tree).read_bytes() == record, "a reap is not recorded"
