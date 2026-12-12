"""Dispatcher spawn invocation: _resolve_hermes_argv and the pinned worker
PYTHONPATH (split of tests/hermes_cli/test_kanban_db.py, t_cf477acc)."""

from __future__ import annotations

import os


from hermes_cli import kanban_db as kb


# ---------------------------------------------------------------------------
# Dispatcher spawn invocation — _resolve_hermes_argv()
#
# Workers spawned by the dispatcher must use a `hermes` invocation that does
# not depend on PATH being set up correctly. cron jobs, systemd User= services,
# launchd jobs, and other detached processes routinely run with a stripped
# $PATH that doesn't include the venv's bin/, so a bare `["hermes", ...]`
# spawn fails with FileNotFoundError and the task gets stuck. The resolver
# prefers the interpreter-bound module form (exactly this install; a PATH
# shim could be attacker-planted or belong to another install, #111569) and
# only falls back to the PATH shim when ``hermes_cli`` is not importable.
# ---------------------------------------------------------------------------


def test_resolve_hermes_argv_prefers_module_form_over_path_shim(monkeypatch):
    """A `hermes` on PATH must not shadow the running install (#111569):
    the module argv wins whenever ``hermes_cli`` is importable; only an
    explicit ``$HERMES_BIN`` overrides it."""
    import shutil
    import sys
    from hermes_cli import kanban_db_dispatch as kbd

    monkeypatch.delenv("HERMES_BIN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/tmp/planted/hermes")
    monkeypatch.setattr(kbd, "_safe_which_no_cwd", lambda name: "/tmp/planted/hermes")
    assert kbd._resolve_hermes_argv() == [sys.executable, "-m", "hermes_cli.main"]

    monkeypatch.setenv("HERMES_BIN", "/opt/hermes/bin/hermes")
    assert kbd._resolve_hermes_argv() == ["/opt/hermes/bin/hermes"]


def test_resolve_hermes_argv_module_actually_runs():
    """The fallback module name must be importable + runnable.

    A unit test that pins the literal string is necessary but not
    sufficient — if `hermes_cli.main` ever loses `if __name__ == "__main__"`
    handling or its argparse setup, `python -m hermes_cli.main --version`
    would fail and so would every dispatcher spawn that hits the fallback.
    Run it as a real subprocess to catch that regression.
    """
    import subprocess
    from hermes_cli import kanban_db_dispatch as kbd
    import shutil
    from unittest import mock

    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("HERMES_BIN", None)
        with mock.patch.object(shutil, "which", return_value=None):
            argv = kbd._resolve_hermes_argv()
    offline = {**os.environ, "HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "NO_PROXY": "", "no_proxy": ""}
    r = subprocess.run(argv + ["--version"], capture_output=True, text=True, timeout=30, check=False, env=offline)
    assert r.returncode == 0, (
        f"`{' '.join(argv)} --version` failed (rc={r.returncode}); "
        f"stderr={r.stderr[:200]!r}"
    )


def test_default_spawn_pins_repo_root_on_module_worker_pythonpath(
    tmp_path, monkeypatch, dispatch_baseline_env
):
    """The dispatcher's worker must carry the import context of the install that spawned it.

    The worker is always ``sys.executable -P -m hermes_cli.kanban_worker_client`` (it only submits
    the claim to the profile owner), and the worker env scrub strips Hermes-owned PYTHONPATH
    entries, so a bare module child died on import and the board auto-blocked (#122299,
    #122487, #122500). The spawned env must put the running install's root first on
    PYTHONPATH. ``-P`` must keep the child's cwd (a worktree workspace is Hermes source) out of
    ``sys.path`` ahead of the pin (regression: test_kanban_worker_workspace_shadow). Main's
    carve-out for a resolved ``hermes`` shim path does not apply here: the worker never runs
    the resolved CLI argv, so a ``$HERMES_BIN``/PATH shim can neither replace the module child
    nor drop the pin. dispatch_baseline_env strips an ambient PYTHONPATH so the observed value
    is only what the dispatcher itself pinned.
    """
    import os
    import sys
    from pathlib import Path

    from hermes_cli import kanban_db_dispatch as kbd

    # The repo root is the folder CONTAINING the hermes_cli package; the
    # dispatcher module lives one level deeper now that kanban_db_dispatch
    # is a folder package, so anchoring on kbd.__file__ points at hermes_cli.
    pkg_file = sys.modules["hermes_cli"].__file__
    assert pkg_file is not None  # a real file package, not a namespace shim
    root = str(Path(pkg_file).resolve().parents[1])
    # Premise the worker depends on: the pinned root resolves the module child.
    assert (Path(root) / "hermes_cli" / "kanban_worker_client.py").is_file()
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))

    captured = {}

    class _FakePopen:
        def __init__(self, cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            self.pid = 4242

    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    task = kb.Task(
        id="t_import_root", title="x", body=None, assignee="coder", status="ready",
        priority=0, created_by=None, created_at=0, started_at=None, completed_at=None,
        workspace_kind="worktree", workspace_path=str(tmp_path / "ws"), claim_lock=None,
        claim_expires=None, tenant=None, branch_name=None,
    )

    for resolved in ([sys.executable, "-m", "hermes_cli.main"], ["/opt/hermes/bin/hermes"]):
        monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda resolved=resolved: resolved)
        kbd._default_spawn(task, str(tmp_path / "ws"))
        assert captured["cmd"][-4:] == [sys.executable, "-P", "-m", "hermes_cli.kanban_worker_client"]
        assert captured["env"]["PYTHONPATH"].split(os.pathsep)[0] == root
