"""``commands.catalog`` response cache (t_65026a17: p50 6.0 s on every menu open).

Measured live: the first open after idle cost 7.0 s and the third 0.22 s — every
request rebuilds the catalog (plugin discovery + skill scan + config read) inside
the request path, and the fleet gateway churns the caches between opens (~12
plugin-discovery sweeps/hour in the gateway log). The fix is the bounded-staleness
response-cache lattice (PR #331 playbook): serve the built response while its stat
signature is stable and the TTL holds; invalidate on skill reload / forced plugin
reload; the env kill switch mirrors HERMES_SESSION_LIST_CACHE_TTL_S.

The cache is opt-in per call site: only request-path callers pass ``cache=True``,
so the existing stub-loader tests (which vary loaders between calls) never hit it.
"""
import os
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest

from tui_gateway import command_discovery as cd
from tui_gateway.command_discovery import command_catalog, invalidate_command_catalog_cache


@contextmanager
def home_scope(home):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    token = set_hermes_home_override(str(home))
    try:
        yield
    finally:
        reset_hermes_home_override(token)


def _stub_loaders(calls: dict, *, plugin_cmds=None, quick=None):
    """module_loader stub: counts plugin/skill lookups so a cache hit is observable."""
    commands_mod = SimpleNamespace(
        COMMAND_REGISTRY=[], command_desktop_meta=lambda c: {},
        _build_description=lambda c: "", SUBCOMMANDS={}, GATEWAY_KNOWN_COMMANDS=frozenset(),
        retired_command_notices=dict)
    plugins_mod = SimpleNamespace(get_plugin_commands=lambda: (
        calls.__setitem__("plugins", calls["plugins"] + 1), dict(plugin_cmds or {}))[1])
    skills_mod = SimpleNamespace(get_interactive_skill_commands=lambda: (
        calls.__setitem__("skills", calls["skills"] + 1), {})[1])
    stubs = {"hermes_cli.commands": commands_mod, "hermes_cli.plugins": plugins_mod,
             "agent.skill_commands": skills_mod}

    def load_cfg():
        calls["cfg"] = calls["cfg"] + 1
        return {"quick_commands": dict(quick or {})}
    return load_cfg, (lambda name: stubs.get(name) or import_module(name))


@pytest.fixture
def hermetic_home(tmp_path, monkeypatch):
    """A profile home with the three signal sources the cache stats, and an empty
    catalog cache with a known TTL for the duration of the test."""
    home = tmp_path / "home"
    (home / "plugins").mkdir(parents=True)
    (home / "skills").mkdir()
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_COMMAND_CATALOG_CACHE_TTL_S", "300")
    invalidate_command_catalog_cache()
    yield home
    invalidate_command_catalog_cache()


def _catalog(home, calls, **kwargs):
    load_cfg, module_loader = _stub_loaders(calls, **kwargs)
    return command_catalog(load_cfg=load_cfg, module_loader=module_loader,
                           scope=home_scope(home), cache=True)


def test_repeated_menu_open_serves_the_cache(hermetic_home):
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    first = _catalog(hermetic_home, calls, plugin_cmds={"probe": {"description": "Probe"}})
    second = _catalog(hermetic_home, calls, plugin_cmds={"probe": {"description": "Probe"}})
    assert calls == {"plugins": 1, "skills": 1, "cfg": 1}, "second open must not run any loader"
    assert second["pairs"] == first["pairs"] and second["commands"] == first["commands"]


def test_cache_is_off_without_the_call_site_flag(hermetic_home):
    """The stub-loader seam (tests, one-shot tools) must never be served a cache entry."""
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    load_cfg, module_loader = _stub_loaders(calls)
    with home_scope(hermetic_home):
        command_catalog(load_cfg=load_cfg, module_loader=module_loader)
        command_catalog(load_cfg=load_cfg, module_loader=module_loader)
    assert calls["plugins"] == 2


def test_kill_switch_zero_rebuilds_every_time(hermetic_home, monkeypatch):
    monkeypatch.setenv("HERMES_COMMAND_CATALOG_CACHE_TTL_S", "0")
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)
    _catalog(hermetic_home, calls)
    assert calls["plugins"] == 2


def test_bogus_ttl_falls_back_to_the_default(hermetic_home, monkeypatch):
    monkeypatch.setenv("HERMES_COMMAND_CATALOG_CACHE_TTL_S", "not-a-number")
    assert cd._catalog_cache_ttl_s() == cd._CATALOG_CACHE_TTL_S_DEFAULT


def test_ttl_crossing_rebuilds(hermetic_home):
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)
    # Playbook recipe: back-date the entry's own monotonic stamp, never sleep.
    assert len(cd._catalog_cache) == 1
    key, (sig, response, at) = next(iter(cd._catalog_cache.items()))
    cd._catalog_cache[key] = (sig, response, at - 301.0)
    _catalog(hermetic_home, calls)
    assert calls["plugins"] == 2


def _dirty_mtime(path: Path) -> None:
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns + 1_000_000, stat.st_mtime_ns + 1_000_000))


def test_plugin_install_touch_rebuilds(hermetic_home):
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)
    _dirty_mtime(hermetic_home / "plugins")
    _catalog(hermetic_home, calls)
    assert calls["plugins"] == 2


def test_bundled_plugin_touch_rebuilds(hermetic_home, monkeypatch):
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)
    import hermes_cli
    bundled = Path(hermes_cli.__file__).resolve().parents[1] / "plugins"
    _dirty_mtime(bundled)
    _catalog(hermetic_home, calls)
    assert calls["plugins"] == 2


def test_skill_install_rebuilds(hermetic_home):
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)
    (hermetic_home / "skills" / "new-skill").mkdir()  # child-name move, no utime needed
    _catalog(hermetic_home, calls)
    assert calls["skills"] == 2


def test_config_edit_rebuilds(hermetic_home):
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)
    _dirty_mtime(hermetic_home / "config.yaml")
    _catalog(hermetic_home, calls)
    assert calls["cfg"] == 2


def test_usage_sidecar_touch_rebuilds(hermetic_home):
    """.usage.json lives inside the scanned skills dir; its atomic rewrite moves the
    dir mtime. The usage counts ARE catalog content, so this is a true invalidation
    (documented coupling, not an accident)."""
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)
    (hermetic_home / "skills" / ".usage.json").write_text("{}", encoding="utf-8")
    _catalog(hermetic_home, calls)
    assert calls["skills"] == 2


def test_two_profiles_do_not_share_entries(tmp_path, monkeypatch):
    """Playbook trap 1: keys carry store identity, not only signatures — profile B
    must never be served profile A's quick commands."""
    home_a, home_b = tmp_path / "homeA", tmp_path / "homeB"
    for home in (home_a, home_b):
        (home / "plugins").mkdir(parents=True)
        (home / "skills").mkdir()
        (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_COMMAND_CATALOG_CACHE_TTL_S", "300")
    invalidate_command_catalog_cache()

    def build(home, quick, calls):
        load_cfg, module_loader = _stub_loaders(calls, quick=quick)
        with home_scope(home):
            return command_catalog(load_cfg=load_cfg, module_loader=module_loader, cache=True)

    calls_a = {"plugins": 0, "skills": 0, "cfg": 0}
    calls_b = {"plugins": 0, "skills": 0, "cfg": 0}
    a = build(home_a, {"alpha": {"type": "alias", "target": "help"}}, calls_a)
    b = build(home_b, {}, calls_b)
    a_keys = {k for k, _d in a["pairs"]}
    assert "/alpha" in a_keys
    assert "/alpha" not in {k for k, _d in b["pairs"]}, f"profile B was served profile A's catalog: {b['pairs']}"


def test_failed_build_is_not_cached(hermetic_home):
    """Playbook: never cache a failed scan. A plugin-discovery failure degrades the
    response (``plugin_discovery_error`` set); that answer is computed and dropped,
    and the next healthy open is still served from the earlier healthy entry."""
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)  # healthy build, cached (no plugins)
    # Dirty a signal so the failed build actually runs (a healthy entry would answer first),
    # then restore the signal byte-exactly so the cached signature matches again.
    cfg = hermetic_home / "config.yaml"
    original_ns = cfg.stat().st_mtime_ns
    _dirty_mtime(cfg)

    def boom():
        raise RuntimeError("boom")
    load_cfg, module_loader = _stub_loaders(calls, plugin_cmds={"probe": {"description": "p"}})
    stubs = {"hermes_cli.plugins": SimpleNamespace(get_plugin_commands=boom),
             "hermes_cli.commands": module_loader("hermes_cli.commands"),
             "agent.skill_commands": module_loader("agent.skill_commands")}
    failed = command_catalog(load_cfg=load_cfg,
                             module_loader=lambda n: stubs.get(n) or import_module(n),
                             scope=home_scope(hermetic_home), cache=True)
    assert failed["plugin_discovery_error"] == "boom"
    os.utime(cfg, ns=(original_ns, original_ns))
    after = _catalog(hermetic_home, calls)
    assert after["plugin_discovery_error"] == "" and after["plugin_commands"] == {}, \
        "the served entry must be the healthy cached one, never the failed response"
    assert calls["plugins"] == 1, "the failed build must not have replaced the cached entry"


def test_hit_returns_a_deep_copy(hermetic_home):
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls, quick={"alpha": {"type": "alias", "target": "help"}})
    hit = _catalog(hermetic_home, calls)
    hit["pairs"].append(["/poison", "x"])
    hit["categories"].clear()
    again = _catalog(hermetic_home, calls)
    assert "/alpha" in {k for k, _d in again["pairs"]} and ["/poison", "x"] not in again["pairs"], \
        "a caller poisoned the cached entry"
    assert again["categories"], "a caller poisoned the cached entry"


def test_invalidate_clears_every_scope(hermetic_home):
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)
    invalidate_command_catalog_cache()
    assert not cd._catalog_cache
    _catalog(hermetic_home, calls)
    assert calls["plugins"] == 2


def test_reload_skills_invalidates_the_catalog_cache(hermetic_home):
    """``/reload-skills`` re-scans skills; the published catalog must not answer from
    the pre-reload entry afterwards."""
    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    _catalog(hermetic_home, calls)
    assert cd._catalog_cache
    with home_scope(hermetic_home):
        from agent.skill_commands import reload_skills
        reload_skills()
    assert not cd._catalog_cache


def test_forced_plugin_reload_invalidates_only_when_the_command_set_moves(hermetic_home):
    """``reload-plugins`` / ``plugins.manage`` force a full plugin sweep. The fleet gateway
    sweeps on a real cadence, so the cache survives a sweep that ends with the same plugin
    identity (nothing the catalog publishes moved) and clears when the plugin or plugin-command
    set actually changed. A non-forced discovery never touches the cache."""
    from contextlib import ExitStack
    from unittest.mock import patch

    from hermes_cli import plugins as plugins_mod

    calls = {"plugins": 0, "skills": 0, "cfg": 0}
    with home_scope(hermetic_home):
        manager = plugins_mod.get_plugin_manager()
        manager._plugin_commands = {"probe": {"handler": None, "description": "p", "plugin": "x"}}
        _catalog(hermetic_home, calls)
        assert cd._catalog_cache
        # Hermetic sweep: the inner loaders are stubbed; the identity after the sweep is set
        # explicitly to the same or a moved value (t_65026a17 gate).
        patched = ("_evict_stale_persistent_registrations",
                   "_refresh_secret_sources_after_discovery", "unload",
                   "_re_register_config_hooks_after_force")

        def sweep(after_commands):
            with ExitStack() as stack:
                for name in patched:
                    stack.enter_context(patch.object(manager, name))
                stack.enter_context(patch.object(manager, "_discover_and_load_inner",
                                                 side_effect=lambda: manager._plugin_commands.update(
                                                     after_commands)))
                manager.discover_and_load(force=True)

        sweep({"probe": {"handler": None, "description": "p", "plugin": "x"}})
        assert cd._catalog_cache, "a same-identity force sweep must not clear the catalog cache"
        sweep({"probe2": {"handler": None, "description": "p2", "plugin": "x"}})
        assert not cd._catalog_cache, "a force sweep that replaced the plugin command set must clear it"
        # A non-forced (idempotent) discovery must NOT invalidate: the catalog stays warm.
        _catalog(hermetic_home, calls)
        assert cd._catalog_cache
        manager.discover_and_load(force=False)
        assert cd._catalog_cache


def test_rpc_handler_requests_the_cache(hermetic_home, monkeypatch):
    """The ws ``commands.catalog`` handler is a request path: it must pass cache=True."""
    captured = {}
    import tui_gateway.command_discovery as discovery

    def fake_catalog(load_cfg=None, module_loader=None, scope=None, cache=False, on_refresh=None):
        captured["cache"] = cache
        captured["on_refresh"] = on_refresh
        return {"pairs": [], "sub": {}, "canon": {}, "commands": {}, "categories": [],
                "skills": {}, "skill_count": 0, "warning": "", "plugin_discovery_error": "",
                "plugin_commands": {}}
    monkeypatch.setattr(discovery, "command_catalog", fake_catalog)
    from tui_gateway import server
    res = server._methods["commands.catalog"](1, {})
    assert "result" in res, res
    assert captured.get("cache") is True
    assert captured.get("on_refresh") is not None
