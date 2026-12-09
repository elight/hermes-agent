"""Verdict-cache contract for user plugin dirs (#147444): a second discovery pass
over unchanged directories must not re-parse them, and any change that can flip a
verdict — new dir, new module, edited module — must invalidate exactly that entry.
Counting uses call-count spies, never sleeps or wall-clock timings."""
import os

import pytest

import plugins.memory as memory_plugins


@pytest.fixture(autouse=True)
def _clean_verdict_cache():
    memory_plugins._DIR_VERDICT_CACHE.clear()
    yield
    memory_plugins._DIR_VERDICT_CACHE.clear()


@pytest.fixture
def user_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "plugins").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_ENABLE_PROJECT_PLUGINS", raising=False)
    # Entry-point enumeration is process-global and not what these tests pin.
    monkeypatch.setattr(memory_plugins, "_iter_entry_points", list)
    return home


def _scan_spy(monkeypatch):
    """Count every real (uncached) verdict scan."""
    calls = {"n": 0}
    real = memory_plugins._is_memory_provider_dir

    def spy(path):
        calls["n"] += 1
        return real(path)

    monkeypatch.setattr(memory_plugins, "_is_memory_provider_dir", spy)
    return calls


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


NON_PROVIDER = "'''A plugin that is definitely not a memory provider.'''\nVALUE = 1\n"
PROVIDER = (
    "from agent.memory_provider import MemoryProvider\n"
    "class P(MemoryProvider):\n    pass\n"
)


def test_repeated_discovery_scans_each_dir_once(user_home, monkeypatch):
    _write(user_home / "plugins" / "cloudmem" / "__init__.py", NON_PROVIDER)
    _write(user_home / "plugins" / "cloudmem" / "impl.py", "x = 2\n")
    calls = _scan_spy(monkeypatch)
    memory_plugins.list_memory_provider_names()
    first = calls["n"]
    assert first >= 1
    memory_plugins.list_memory_provider_names()
    assert calls["n"] == first  # served from the verdict cache


def test_new_provider_dir_shows_up_without_a_restart(user_home, monkeypatch):
    calls = _scan_spy(monkeypatch)
    memory_plugins.list_memory_provider_names()
    _write(user_home / "plugins" / "latermem" / "__init__.py", PROVIDER)
    assert "latermem" in memory_plugins.list_memory_provider_names()
    assert calls["n"] >= 1  # the new dir was actually scanned, not a stale miss


def test_new_module_flips_a_cached_miss(user_home, monkeypatch):
    pkg = user_home / "plugins" / "cloudmem"
    _write(pkg / "__init__.py", NON_PROVIDER)
    memory_plugins.list_memory_provider_names()  # primes the cache: not a provider
    _write(pkg / "provider.py", PROVIDER)
    assert "cloudmem" in memory_plugins.list_memory_provider_names()


def test_edited_module_refreshes_the_verdict(user_home, monkeypatch):
    pkg = user_home / "plugins" / "cloudmem"
    _write(pkg / "__init__.py", PROVIDER)
    assert "cloudmem" in memory_plugins.list_memory_provider_names()
    _write(pkg / "__init__.py", NON_PROVIDER)
    # Deterministic mtime bump: the signature reads st_mtime_ns directly.
    st = (pkg / "__init__.py").stat()
    os.utime(pkg / "__init__.py", ns=(st.st_atime_ns, st.st_mtime_ns + 10**6))
    assert "cloudmem" not in memory_plugins.list_memory_provider_names()


def test_stat_denied_dir_bypasses_the_cache(user_home, monkeypatch):
    pkg = user_home / "plugins" / "cloudmem"
    _write(pkg / "__init__.py", PROVIDER)
    calls = _scan_spy(monkeypatch)

    def deny(self):
        raise PermissionError("mock mode 000")

    monkeypatch.setattr("pathlib.Path.stat", deny)
    # A signature that cannot be read must neither read nor write the cache: the
    # wrapper answers straight from the underlying heuristic every single time, so
    # a transient permission failure cannot be stored or masked by a stale verdict.
    verdict = memory_plugins._is_memory_provider_dir_cached(pkg)
    assert memory_plugins._DIR_VERDICT_CACHE == {}
    assert memory_plugins._is_memory_provider_dir_cached(pkg) is verdict
    assert calls["n"] == 2  # re-evaluated both times, nothing served from cache


def test_path_spellings_share_one_cache_entry(user_home, monkeypatch):
    _write(user_home / "plugins" / "cloudmem" / "__init__.py", NON_PROVIDER)
    calls = _scan_spy(monkeypatch)
    direct = user_home / "plugins" / "cloudmem"
    spelled = direct.parent / ".." / "plugins" / "cloudmem"  # same dir, other spelling
    assert str(direct.resolve()) == str(spelled.resolve())
    assert memory_plugins._is_memory_provider_dir_cached(direct) is False
    assert memory_plugins._is_memory_provider_dir_cached(spelled) is False
    assert calls["n"] == 1
