"""Plugin declarations survive the cross-process cache unchanged (#t_3d536715)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pm import declaration_cache, plugin_declarations
from pm.plugin_declarations import read_python_declaration


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(declaration_cache, "_store_root", lambda: store)
    monkeypatch.setattr(declaration_cache, "_memory", None)
    yield store
    monkeypatch.setattr(declaration_cache, "_memory", None)
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})


def _member(root: Path, name: str, manifest: str, pyproject: str | None = None) -> Path:
    member = root / name
    member.mkdir(parents=True)
    (member / "plugin.yaml").write_text(manifest, encoding="utf-8")
    if pyproject is not None:
        (member / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    return member


def _counting_reads(monkeypatch) -> list:
    calls = []
    original = plugin_declarations._read_python_declaration

    def counting(plugin_dir):
        calls.append(plugin_dir)
        return original(plugin_dir)

    monkeypatch.setattr(plugin_declarations, "_read_python_declaration", counting)
    return calls


def test_declaration_is_computed_once_then_served_from_cache(tmp_path, monkeypatch):
    member = _member(tmp_path, "member", "name: first\npip_dependencies: ['fixturedep>=1']\n")
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    calls = _counting_reads(monkeypatch)

    first = read_python_declaration(member)
    second = read_python_declaration(member)

    assert calls == [member]  # the second read never touched the tree
    assert second.requirements == first.requirements == ("fixturedep>=1",)
    assert second.files == first.files == (member / "plugin.yaml",)
    assert isinstance(second.files[0], Path)
    assert second.manifest == first.manifest == {"name": "first", "pip_dependencies": ["fixturedep>=1"]}


def test_edited_manifest_invalidates_without_a_size_change(tmp_path, monkeypatch):
    member = _member(tmp_path, "member", "name: first\npip_dependencies: ['fixturedep>=1']\n")
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    read_python_declaration(member)
    manifest = member / "plugin.yaml"
    manifest.write_text("name: second\npip_dependencies: ['fixturedep>=2']\n", encoding="utf-8")
    os.utime(manifest, ns=(manifest.stat().st_atime_ns, manifest.stat().st_mtime_ns + 10**9))

    declaration = read_python_declaration(member)

    assert declaration.requirements == ("fixturedep>=2",)
    assert declaration.manifest["name"] == "second"


def test_unwatched_file_arrival_leaves_the_valid_row_alone(tmp_path, monkeypatch):
    member = _member(tmp_path, "member", "name: first\n")
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    first = read_python_declaration(member)
    (member / "requirements.txt").write_text("fixturedep\n", encoding="utf-8")

    # The declaration reads plugin.yaml / plugin.yml / plugin.json / pyproject.toml
    # and nothing else, so a file outside that set cannot change the answer.
    # Whole-tree byte accuracy is members_stamp's job, not this cache's.
    calls = _counting_reads(monkeypatch)
    second = read_python_declaration(member)
    assert calls == []
    assert second == first


def test_pyproject_arrival_invalidates(tmp_path, monkeypatch):
    member = _member(tmp_path, "member", "name: first\n")
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    read_python_declaration(member)
    pyproject = member / "pyproject.toml"
    pyproject.write_text('[project]\nname = "member"\nversion = "1"\n'
                         'dependencies = ["fixturedep>=2"]\n[build-system]\nrequires = ["hatchling"]\n',
                         encoding="utf-8")
    os.utime(pyproject, ns=(pyproject.stat().st_atime_ns, pyproject.stat().st_mtime_ns + 10**9))

    calls = _counting_reads(monkeypatch)
    declaration = read_python_declaration(member)
    assert calls == [member]
    assert declaration.requirements == ("fixturedep>=2",)
    assert declaration.pyproject == pyproject


def test_manifest_removal_invalidates(tmp_path, monkeypatch):
    member = tmp_path / "member"
    member.mkdir()
    (member / "plugin.json").write_text(
        '{"$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",'
        ' "name": "portable", "version": "1.0.0"}', encoding="utf-8")
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    first = read_python_declaration(member)
    assert first.manifest.get("name") == "portable"
    (member / "plugin.json").unlink()

    calls = _counting_reads(monkeypatch)
    second = read_python_declaration(member)
    assert calls == [member]
    assert second.manifest == {}


def test_broken_manifest_symlink_invalidates(tmp_path, monkeypatch):
    member = _member(tmp_path, "member", "name: first\n")
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    read_python_declaration(member)
    manifest = member / "plugin.yaml"
    manifest.unlink()
    manifest.symlink_to(member / "nowhere.yaml")

    calls = _counting_reads(monkeypatch)
    declaration = read_python_declaration(member)
    assert calls == [member]
    assert declaration.manifest == {}


def test_caller_mutation_never_reaches_the_next_reader(tmp_path, monkeypatch):
    member = _member(tmp_path, "member", "name: first\ndepends: [requests]\n")
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    first = read_python_declaration(member)
    first.manifest["name"] = "mutated"

    second = read_python_declaration(member)

    assert second.manifest["name"] == "first"


def test_second_process_loads_from_the_cache_file(tmp_path, monkeypatch):
    member = _member(tmp_path, "member", "name: first\npip_dependencies: ['fixturedep>=1']\n",
                     '[project]\nname = "member"\nversion = "1"\nrequires-python = ">=3.11"\n'
                     'dependencies = ["fixturedep>=1"]\n[tool.uv]\npackage = false\n')
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    first = read_python_declaration(member)
    assert (tmp_path / "store" / declaration_cache.CACHE_FILE_NAME).is_file()

    # A fresh process: no memory, no manifest cache; only the cache file remains.
    monkeypatch.setattr(declaration_cache, "_memory", None)
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    calls = _counting_reads(monkeypatch)
    second = read_python_declaration(member)

    assert calls == []
    assert second == first
    assert second.pyproject == first.pyproject == member / "pyproject.toml"
    # package=false and no build-system: metadata-only member, no packages installed.
    assert second.pyproject_installs == first.pyproject_installs is False


def test_corrupt_cache_file_falls_back_to_computing(tmp_path, monkeypatch):
    member = _member(tmp_path, "member", "name: first\n")
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    (tmp_path / "store" / declaration_cache.CACHE_FILE_NAME).write_text("{ not json", encoding="utf-8")
    monkeypatch.setattr(declaration_cache, "_memory", None)

    declaration = read_python_declaration(member)

    assert declaration.manifest == {"name": "first"}
    document = json.loads((tmp_path / "store" / declaration_cache.CACHE_FILE_NAME).read_text())
    assert str(member) in document["entries"]


def test_pyproject_without_project_table_keeps_legacy_path(tmp_path, monkeypatch):
    member = _member(tmp_path, "member", "name: tooling\npip_dependencies: ['fixturedep>=1,<2']\n",
                     '[tool.ruff]\ntarget-version = "py311"\n')
    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    first = read_python_declaration(member)
    assert first.pyproject is None
    assert first.requirements == ("fixturedep>=1,<2",)

    monkeypatch.setattr(plugin_declarations, "_manifest_cache", {})
    assert read_python_declaration(member) == first


def _names_isolated(monkeypatch):
    monkeypatch.setattr(declaration_cache, "_pending_name_rows", 0)
    monkeypatch.setattr(declaration_cache, "_atexit_hooked", True)


def test_name_row_batches_until_the_flush_threshold(tmp_path, isolated_cache, monkeypatch):
    """Name rows accumulate in memory and reach the file only in batches."""
    _names_isolated(monkeypatch)
    member = _member(tmp_path, "member", "name: mem\n")
    assert declaration_cache.get_manifest_name(member) is declaration_cache.MISS
    declaration_cache.put_manifest_name(member, "mem")
    assert declaration_cache.get_manifest_name(member) == "mem"
    assert not (isolated_cache / declaration_cache.CACHE_FILE_NAME).exists()
    declaration_cache.flush()
    document = json.loads((isolated_cache / declaration_cache.CACHE_FILE_NAME)
                        .read_text(encoding="utf-8"))
    row = document["entries"]["name\0" + str(member)]
    assert json.loads(row["json"]) == "mem"


def test_name_row_invalidates_on_a_manifest_edit(tmp_path, isolated_cache, monkeypatch):
    """A manifest edit moves the watched stat identity: the row is dead."""
    _names_isolated(monkeypatch)
    member = _member(tmp_path, "member", "name: mem\n")
    declaration_cache.put_manifest_name(member, "mem")
    declaration_cache.flush()
    (member / "plugin.yaml").write_text("name: mem2\n", encoding="utf-8")
    assert declaration_cache.get_manifest_name(member) is declaration_cache.MISS


def test_malformed_name_answer_crosses_processes(tmp_path, isolated_cache, monkeypatch):
    """A cached None means malformed manifest: a real answer, not a miss."""
    _names_isolated(monkeypatch)
    member = tmp_path / "member"
    member.mkdir()
    (member / "plugin.json").write_text("{ not json", encoding="utf-8")
    declaration_cache.put_manifest_name(member, None)
    declaration_cache.flush()
    monkeypatch.setattr(declaration_cache, "_memory", None)
    assert declaration_cache.get_manifest_name(member) is None


def test_core_closure_round_trips_across_processes(tmp_path, isolated_cache, monkeypatch):
    """A closure parsed once serves the next process, keyed on lock bytes + env."""
    from pm.plugin_declarations import CoreBaseClosure

    _names_isolated(monkeypatch)
    lock = tmp_path / "uv.lock"
    lock.write_text("# lock bytes\n", encoding="utf-8")
    env = [("implementation_name", "cpython")]
    closure = CoreBaseClosure(
        versions={"rich": frozenset({"13.0"}), "click": frozenset({"8.0"})},
        extras=frozenset({("hermes-agent", "mcp")}),
        extra_targets={("hermes-agent", "mcp"): frozenset({"mcp"})},
    )
    assert declaration_cache.get_core_closure(lock, env, ()) is declaration_cache.MISS
    declaration_cache.put_core_closure(lock, env, (), closure)
    monkeypatch.setattr(declaration_cache, "_memory", None)
    got = declaration_cache.get_core_closure(lock, env, ())
    assert isinstance(got, CoreBaseClosure)
    assert got.versions["rich"] == frozenset({"13.0"})
    assert ("hermes-agent", "mcp") in got.extra_targets


def test_core_closure_rows_follow_the_lock_bytes_env_and_extras(tmp_path, isolated_cache, monkeypatch):
    """A rewritten lock, a different env or different extras must not hit the row."""
    from pm.plugin_declarations import CoreBaseClosure

    _names_isolated(monkeypatch)
    lock = tmp_path / "uv.lock"
    lock.write_text("# a\n", encoding="utf-8")
    env = []
    declaration_cache.put_core_closure(lock, env, (), CoreBaseClosure(versions={}, extras=frozenset()))
    assert declaration_cache.get_core_closure(lock, env, ("mcp",)) is declaration_cache.MISS
    assert declaration_cache.get_core_closure(lock, [("os_name", "nt")], ()) is declaration_cache.MISS
    lock.write_text("# b\n", encoding="utf-8")
    st = lock.stat()
    os.utime(lock, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert declaration_cache.get_core_closure(lock, env, ()) is declaration_cache.MISS


def test_none_closure_is_a_real_answer(tmp_path, isolated_cache, monkeypatch):
    """The conservative None (unparseable lock) crosses too, so nobody re-walks it."""
    _names_isolated(monkeypatch)
    lock = tmp_path / "uv.lock"
    lock.write_text("garbage\n", encoding="utf-8")
    declaration_cache.put_core_closure(lock, [], (), None)
    monkeypatch.setattr(declaration_cache, "_memory", None)
    assert declaration_cache.get_core_closure(lock, [], ()) is None
