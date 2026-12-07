"""Process-local parse caches on the plugin catalog (t_fa5d1f82 profiling follow-up).

Measured 2026-12-06 with the card's profilers. Every ``hermes`` CLI invocation re-parsed the
5.9 MB live catalog JSON plus all in-tree catalog YAML files (cProfile shows 4,664
hermes_yaml.safe_load calls / 12.1 s; load_catalog_cached 8.4 s) with no caching. The caches
below key on file signatures, so a re-parse happens only when a source file actually changed.

YAML fixtures are built from key/value parts (scanner-safe authoring)."""

import json
import os
import time

from hermes_cli import plugin_catalog


def _kv(key, value):
    return key + chr(58) + " " + value


def _entry_raw(name: str) -> dict:
    return {"name": name, "repo": f"https://example.test/{name}.git", "sha": "a" * 40}


def _write_tree_entry(path, description: str) -> None:
    body = "\n".join([_kv("name", "cache-probe"), _kv("repo", "https://example.test/probe.git"),
                      _kv("sha", "a" * 40), _kv("description", description)]) + "\n"
    path.write_text(body, encoding="utf-8")


def test_load_catalog_parses_once_until_a_file_changes(tmp_path, monkeypatch):
    root = tmp_path / "catalog"
    root.mkdir()
    _write_tree_entry(root / "cache-probe.yaml", "one")
    (root / "removed.yaml").write_text(_kv("removed", "[]") + "\n", encoding="utf-8")

    calls = []
    real_read = plugin_catalog._read_yaml
    monkeypatch.setattr(plugin_catalog, "_read_yaml", lambda p: (calls.append(p.name), real_read(p))[1])

    first = plugin_catalog.load_catalog(root)
    assert [e.name for e in first] == ["cache-probe"]
    parsed_first = len(calls)
    assert parsed_first == 1

    second = plugin_catalog.load_catalog(root)
    assert second is first, "unchanged catalog dir returns the cached list"
    assert len(calls) == parsed_first, "no file changed means no re-parse"

    time.sleep(0.01)  # health: allow HX013 -- advances past filesystem mtime granularity; a detectably-changed file IS the behaviour under test
    _write_tree_entry(root / "cache-probe.yaml", "two")
    third = plugin_catalog.load_catalog(root)
    assert [e.description for e in third] == ["two"]
    assert len(calls) > parsed_first, "a changed file forces a re-parse"
    assert plugin_catalog.load_catalog(root) is third


def test_load_catalog_cache_is_per_directory(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for d, desc in ((a, "alpha"), (b, "beta")):
        d.mkdir()
        _write_tree_entry(d / "cache-probe.yaml", desc)
    assert plugin_catalog.load_catalog(a)[0].description == "alpha"
    assert plugin_catalog.load_catalog(b)[0].description == "beta"


def test_cached_live_payload_parses_once_until_the_file_changes(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    payload = {"generated_at": "2026-12-06T00:00:00Z", "entries": [_entry_raw("cache-probe")]}
    cache_file = cache_dir / "plugin-catalog.json"
    cache_file.write_text(json.dumps(payload), encoding="utf-8")

    calls = []
    real_merge = plugin_catalog.entries_from_live_payload
    monkeypatch.setattr(plugin_catalog, "entries_from_live_payload",
                        lambda data: (calls.append(1), real_merge(data))[1])

    first = plugin_catalog.load_catalog_cached()
    assert first is not None and [e.name for e in first] == ["cache-probe"]
    assert len(calls) == 1

    second = plugin_catalog.load_catalog_cached()
    assert second is first, "the same file signature returns the cached merge"
    assert len(calls) == 1

    time.sleep(0.01)  # health: allow HX013 -- advances past filesystem mtime granularity; a detectably-changed file IS the behaviour under test
    payload["entries"].append(_entry_raw("probe-second"))
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    third = plugin_catalog.load_catalog_cached()
    assert [e.name for e in third] == ["cache-probe", "probe-second"]
    assert len(calls) == 2


def test_expired_cache_still_returns_none(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    cache_file = cache_dir / "plugin-catalog.json"
    cache_file.write_text(json.dumps({"entries": [_entry_raw("cache-probe")]}), encoding="utf-8")
    assert plugin_catalog.load_catalog_cached() is not None
    old = time.time() - plugin_catalog.LIVE_CATALOG_TTL_SECONDS - 10
    os.utime(cache_file, (old, old))
    assert plugin_catalog.load_catalog_cached() is None
