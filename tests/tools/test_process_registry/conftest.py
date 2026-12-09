"""Shared fixtures for the process-registry test package (t_1d91de9b).

The autouse fixtures are package-wide on purpose: they pin the systemd-scope
probe cache and keep the spawn-path payload probe out of the real Hermes
home (t_f96e9788). Narrowing their scope to one module re-opens the
ambient-gateway leak that fix closed.
"""

import pytest

from tools.process_registry import ProcessRegistry

@pytest.fixture()
def registry(monkeypatch):
    """A fresh ProcessRegistry. Fake Popen pids never reach the owner-death supervisor: a live pgid would start it."""
    monkeypatch.setattr("hermes_cli.process_identity._update_supervised_pgids", lambda verb, pgids: None)
    return ProcessRegistry()


@pytest.fixture(autouse=True)
def _reset_systemd_scope_cache():
    """Reset the cached ``systemd-run --user --scope`` availability flag
    before each test so a probe run on a real systemd host (where
    ``INVOCATION_ID`` is set) doesn't leak into tests that mock
    ``subprocess.Popen``. Tests that exercise the probe directly reset the
    cache themselves."""
    from gateway import systemd_scope

    original = systemd_scope._SYSTEMD_SCOPE_AVAILABLE
    systemd_scope._SYSTEMD_SCOPE_AVAILABLE = False
    yield
    systemd_scope._SYSTEMD_SCOPE_AVAILABLE = original


@pytest.fixture(autouse=True)
def _hermetic_payload_probe(tmp_path, monkeypatch):
    """Keep the spawn-path payload probe out of the real Hermes home (t_f96e9788).

    Every ``spawn_local`` sanitizes the child env, and the PATH step asks pm
    for the sealed-payload manifest sitting BESIDE the project root
    (``<root>/../manifest.json``, tools/environments/local.py
    ``_resolve_hermes_bin_dir``). When pytest runs from a checkout inside
    ``~/.hermes`` — kanban dispatcher worktrees, any gateway-hosted session,
    none of which CI reproduces — that sibling lives inside the guarded home,
    and tests/home_io_guard.py turns the probe's tolerated OSError miss into a
    fatal AssertionError on every spawn. Resolve the project root from a
    tempdir instead: the probe misses exactly as it does from a neutral
    checkout and falls through to the same ``which hermes`` fallback. The
    module cache is pinned to unset per test so an ambient resolution can
    never leak in or out. ``pm``'s own resolver is ``__file__``-based (an
    editable install puts it inside the checkout) and cannot be redirected
    that way: ``HERMES_RUNTIME_DIR`` pins ``pm.environments.store_root``
    through its documented override, and ``pm.paths.store_root`` is patched
    too because some tests spawn under ``patch.dict(os.environ, ...,
    clear=True)`` where only the attribute patch survives. Both point at
    tempdirs — the same miss a neutral checkout gets, without ever statting
    the guarded tree.
    """
    import pm.paths as _pm_paths
    import tools.environments.local as _local_env

    fake_root = tmp_path / "payload-probe-root"
    fake_root.mkdir()
    fake_runtime = tmp_path / "runtime-store"
    monkeypatch.setenv("HERMES_RUNTIME_DIR", str(fake_runtime))
    monkeypatch.setattr(_pm_paths, "store_root", lambda: fake_runtime)
    monkeypatch.setattr(_local_env, "project_root_str", lambda: str(fake_root))
    monkeypatch.setattr(_local_env, "_HERMES_BIN_DIR", _local_env._SENTINEL)
    monkeypatch.setattr(_local_env, "_HERMES_BIN_DIR_IS_PAYLOAD", False)
