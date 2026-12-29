"""A catalog refresh that rewrites the live cache byte-for-byte must not put the default-plugin
settled fast path out of reach (t_fa5d1f82). The mtime-based signature churned on every verbatim
rewrite (TTL refetches write the same payload, profile syncing copies the file too), so the settled
marker never matched again and EVERY start paid the full catalog re-parse (~6.4 s on the live box,
2693 entry YAMLs). The signature is now a content hash, and a verified settled slow pass re-stamps
the marker: one slow start after a real content change, fast starts after that."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import hermes_cli.plugin_catalog as pc
import pm.plugins_state
from hermes_cli import default_plugins

DOC = {"generated_at": "2026-12-01T00:00:00+00:00", "entries": [], "removed": []}


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    (hermes_home / "config.yaml").write_text("security:\n  allow_lazy_installs: true\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    monkeypatch.delenv("HERMES_CONFIG_BACKEND", raising=False)
    return hermes_home


def _cache_file(tmp_path, monkeypatch, doc=DOC):
    cache = tmp_path / "cache" / "plugin-catalog.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(doc))
    monkeypatch.setattr(pc, "_live_cache_path", lambda: cache)
    return cache


def test_signature_survives_verbatim_rewrite(tmp_path, monkeypatch):
    cache = _cache_file(tmp_path, monkeypatch)
    sig1 = pc.live_cache_signature()
    assert sig1 is not None and sig1.startswith("sha256:")
    # Same bytes, new mtime — exactly what a TTL refetch or a profile-sync copy does.
    cache.write_text(json.dumps(DOC))
    stale = time.time() - 120
    os.utime(cache, (stale, stale))
    assert pc.live_cache_signature() == sig1


def test_signature_changes_when_content_changes(tmp_path, monkeypatch):
    cache = _cache_file(tmp_path, monkeypatch)
    sig1 = pc.live_cache_signature()
    cache.write_text(json.dumps({**DOC, "entries": [{"name": "x"}]}))
    assert pc.live_cache_signature() != sig1


def test_expired_cache_has_no_signature(tmp_path, monkeypatch):
    cache = _cache_file(tmp_path, monkeypatch)
    expired = time.time() - pc.LIVE_CATALOG_TTL_SECONDS - 60
    os.utime(cache, (expired, expired))
    assert pc.live_cache_signature() is None


def test_verified_slow_pass_refreshes_marker_and_next_start_is_fast(home, tmp_path, monkeypatch):
    """A stale pinned signature costs one slow start, not every start: the verified slow pass must
    re-stamp the marker so the NEXT start takes _fast_settled_hit."""
    monkeypatch.setattr(default_plugins, "_identity", lambda: "aaaa1111")
    monkeypatch.setattr(pm.plugins_state, "dependency_homes", lambda: [home])
    monkeypatch.setattr(pc, "get_catalog_dir", lambda: tmp_path / "empty-in-tree")
    monkeypatch.setattr(pc, "_in_tree_catalog_time", None)
    monkeypatch.setattr(default_plugins, "spawn_install",
                        lambda h=None: pytest.fail("a verified settled pass must not spawn"))
    monkeypatch.setattr(pc, "fetch_live_catalog",
                        lambda **_k: pytest.fail("the settled verification path must not fetch"))

    # A non-default live entry keeps the payload valid while the default set stays empty.
    entry = {"name": "some-plugin", "repo": "https://example.invalid/r", "sha": "a" * 40,
             "description": "d", "maintainer": "m", "tier": "community"}
    cache = home / "cache" / "plugin-catalog.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"generated_at": "2099-01-01T00:00:00+00:00", "entries": [entry],
                                 "removed": []}), encoding="utf-8")

    # Marker valid for this revision, but pinned to a signature the cache no longer carries.
    default_plugins._write_settled(
        home / "cache" / "default-plugins.settled",
        "aaaa1111",
        default_plugins._defaults_hash([]),
        default_names=[],
        live_cache_sig="1700000000000000000:1",
    )
    assert default_plugins._fast_settled_hit(home, [home]) is False

    assert default_plugins.step_install_default_plugins() == {"ok": True}

    rec = default_plugins._read_settled_record(home / "cache" / "default-plugins.settled")
    assert rec["live_cache_sig"] == {
        str(pc._live_cache_path()): pc.live_cache_signature(),
    }
    assert rec["identity"] == "aaaa1111" and rec["defaults"] == []

    # The next start is fast and touches neither the network nor the spawner.
    assert default_plugins._fast_settled_hit(home, [home]) is True
    assert default_plugins.step_install_default_plugins() == {"ok": True}
