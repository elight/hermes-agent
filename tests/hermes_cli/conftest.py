"""Fixtures shared across hermes_cli tests."""

from __future__ import annotations

import os

import pytest


@pytest.fixture
def all_assignees_spawnable(monkeypatch):
    """Pretend every assignee maps to a real Hermes profile.

    Most dispatcher tests use synthetic assignees ("alice", "bob") that
    don't correspond to actual profile directories on disk. Without this
    patch, the dispatcher's profile-exists guard (PR #20105) routes
    those tasks into ``skipped_nonspawnable`` instead of spawning, which
    would break tests that assert spawn behavior.
    """
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)


@pytest.fixture
def hermetic_pm_store(tmp_path, monkeypatch):
    """Anchor the PM store root in this test's temp dir, away from the checkout.

    The plugin manager lazy-discovers on the first hook delivery (``plugins
    .has_hook`` → ``_delivery_manager`` → ``discover_and_load``). Discovery
    resolves the PM declaration-cache store root from the CHECKOUT's own
    location (``pm.paths.repo_root`` → ``writable_store_root``, which stats a
    ``manifest.json`` beside each candidate root). When the checkout sits
    inside the real ``~/.hermes`` (a kanban workspace or ``~/.hermes`` clone)
    and the process's real ``$HOME`` is a live production home, those probes
    trip the ``home_io_guard`` ("TEST BUG: file I/O against the REAL hermes
    home: …/manifest.json"); ``kanban_db._kanban_observer_consumed`` swallows
    the raise as "no subscriber", the ``on_kanban_dispatch_tick`` hook never
    fires, and hook-observing tests go red on host state, not on the diff
    (t_e7661b06).

    ``HERMES_RUNTIME_DIR`` is PM's documented store override:
    ``pm.environments.store_root`` returns it BEFORE any manifest/stamp
    probe, so discovery stays real (it loads zero plugins from the isolated
    ``HERMES_HOME``) while its on-disk cache lands in the temp dir. The test
    moves the store root; it does not skip discovery.
    """
    runtime = tmp_path / "pm-runtime"
    runtime.mkdir()
    monkeypatch.setenv("HERMES_RUNTIME_DIR", str(runtime))
    return runtime


@pytest.fixture
def dispatch_baseline_env(monkeypatch):
    """Put the ambient environment in the shape a fresh dispatcher shell has.

    Tests that drive ``kanban_db_dispatch._default_spawn`` assert the shape
    of a dispatcher process started from a clean terminal. A kanban worker's
    shell exports ~30 variables that lie about that (t_68ee476e):

    * ``INVOCATION_ID``/``SYSTEMD_EXEC_PID`` (systemd-injected) make
      ``tools.process_registry.restart_safe_gateway_child_argv`` take the
      managed-systemd scope branch, so a Task without a current run id dies
      with ``cannot create restart-safe systemd scope`` before any
      assertion runs. This is what turned the tests red from a worker shell.
    * ``HERMES_*`` carries the caller's live board and identity
      (``HERMES_KANBAN_DB``/``HERMES_KANBAN_WORKSPACES_ROOT`` outrank
      ``HERMES_HOME`` when the dispatcher resolves the board paths it pins
      into the child env). The root test sandbox happens to clear the board
      pins during a normal suite run, but spawn tests must not depend on
      that fixture ordering, so they scrub their own baseline.

    ``_HERMES_GATEWAY`` (supervised-gateway marker) and ``PYTHONPATH`` are
    also stripped so a test observes only what the dispatcher itself pins.
    ``monkeypatch`` restores every scrubbed key at teardown.
    """
    scrubbed = [
        key
        for key in os.environ
        if key.startswith("HERMES_")
        or key in {"_HERMES_GATEWAY", "INVOCATION_ID", "SYSTEMD_EXEC_PID", "PYTHONPATH"}
    ]
    for key in scrubbed:
        monkeypatch.delenv(key, raising=False)
    return scrubbed


@pytest.fixture
def indeterminate_updater_checkout(monkeypatch):
    """Make update fleet-scope treat the updater's OWN checkout as unknown.

    ``update_fleet_scope`` leaves a runtime alone when it can prove the runtime
    runs a DIFFERENT Hermes checkout than the update is updating
    (``gateway_pid_foreign_checkout`` vs ``_updater_code_root``). Pause tests
    fabricate gateway look-alikes whose argv[0] is the TEST process's
    interpreter, and some use ``os.getpid()`` as a live gateway identity. When
    CI runs the checkout-under-update's own in-checkout venv both sides resolve
    to one checkout and the rule stays out of the way — but running a worktree
    through another checkout's shared venv (this repo's documented dev layout)
    makes every fabricated gateway read "another Hermes checkout — left alone":
    the fleet empties before the assertions and the home/argv/rollback contract
    under test never executes. Pinning the updater's root to ``None`` selects
    the rule's documented fallback ("an unreadable code root falls back to the
    home rule"), so the HOME/argv predicates run on every host. The checkout
    rule itself stays pinned by tests/hermes_cli/test_update_checkout_scope.py.
    """
    from hermes_cli import update_receipt
    monkeypatch.setattr(update_receipt, "_updater_code_root", lambda: None)


@pytest.fixture(autouse=True)
def _suppress_concurrent_hermes_gate(request, monkeypatch):
    """Default ``_detect_concurrent_hermes_instances`` to ``[]`` for every test.

    The Windows update path now refuses to proceed when another
    ``hermes.exe`` is detected (issue #26670). On a developer's Windows
    machine running the test suite via ``hermes`` itself, this would
    flag the running agent as a concurrent instance and abort every
    ``cmd_update`` test. Tests that want to exercise the gate explicitly
    re-patch ``_detect_concurrent_hermes_instances`` with their own
    return value — autouse here gives a clean default without touching
    the rest of the suite.

    Tests that need to call the REAL function (e.g. unit tests for the
    helper itself) opt out with ``@pytest.mark.real_concurrent_gate``.
    """
    if request.node.get_closest_marker("real_concurrent_gate"):
        return
    try:
        from hermes_cli import main as _cli_main
    except Exception:
        return
    # raising=False: under pytest's per-test spawn isolation, a concurrent
    # xdist worker importing a module that transitively touches hermes_cli.main
    # can briefly expose a partially-initialized module object here — one where
    # _detect_concurrent_hermes_instances isn't defined yet. A bare setattr
    # would raise AttributeError and error the (unrelated) test. The attribute
    # always exists once main.py finishes importing, so a no-op when it's
    # transiently absent is the correct, race-free default.
    monkeypatch.setattr(
        _cli_main,
        "_detect_concurrent_hermes_instances",
        lambda *_a, **_k: [],
        raising=False,
    )


@pytest.fixture(autouse=True)
def _private_repo_checkout_lock(monkeypatch, tmp_path_factory):
    """``cmd_update`` locks the checkout it runs from: in tests, this repository, whose git
    common dir every parallel test process (and, from a linked worktree, the live install's
    ``hermes update``) shares. Give each test its own lock file for THIS repo; lock tests on
    fixture checkouts are unaffected."""
    from pathlib import Path

    from hermes_cli import update_lock

    repo = Path(update_lock.__file__).resolve().parents[1]
    real = update_lock.checkout_lock_path
    private = tmp_path_factory.mktemp("checkout-lock") / "hermes-update.lock"

    def checkout_lock_path(install_root=None):
        root = Path(install_root) if install_root else repo
        return private if root.resolve() == repo else real(install_root)

    monkeypatch.setattr(update_lock, "checkout_lock_path", checkout_lock_path)


@pytest.fixture(autouse=True)
def _source_channels_resolve_locally(request, monkeypatch):
    """Every unflagged ``hermes update`` resolves its channel through R2; tests must
    not reach the network for that. Default every channel to a ``source-branch``
    record delivering ``origin/<name>`` through the documented seam. Channel tests
    that model records themselves re-patch ``_resolve_channel`` after this runs;
    the marker opts out entirely for tests of the reader's own network path.
    """
    if request.node.get_closest_marker("real_release_channels"):
        return
    from hermes_cli import source_releases
    from hermes_cli.release_channels import ChannelResolution

    def resolve(name, repository):
        record = {"schema": 1, "name": name, "repository": repository, "policy": "source-branch",
                  "state": "active", "identity": None, "nextSequence": 1, "head": None,
                  "delivery": {"kind": "source-branch", "branch": name}}
        return ChannelResolution(record, record, None)

    monkeypatch.setattr(source_releases, "_resolve_channel", resolve)
    # stable reads GitHub releases directly; keep it off the network the same way.
    monkeypatch.setattr(source_releases, "_resolve_stable", lambda repository, *_: source_releases.SourceTarget(
        "stable", "stable", repository, branch="stable"))


@pytest.fixture(autouse=True)
def _no_detached_commit_graph_writer(monkeypatch):
    """The update's maintenance starts a detached ``git commit-graph write`` on the checkout it ran
    from: in a test, this repository or a tmp copy deleted under it. In-process runs never spawn it."""
    from hermes_cli import git_commit_graph

    monkeypatch.setattr(git_commit_graph, "spawn_commit_graph_refresh", lambda root: False)


@pytest.fixture(autouse=True)
def _discharge_host_update_obligation():
    """Start and end every ``hermes_cli`` test with NO host update-restart obligation.

    The record is host-scoped on purpose (one multiplexer per host), so it lives in the
    per-OS-USER host state dir — not in the per-test ``HERMES_HOME``. The root conftest pins
    that dir per test only when the caller supplied no ``HERMES_GATEWAY_LOCK_DIR`` (#118097
    keeps the documented override working), so with one set every test in a file shares it and
    a test that arms the obligation makes the next one read a restart it never owed. Clearing
    the record — rather than re-pinning the dir — leaves that override rule untouched.
    """

    def _clear() -> None:
        try:
            from hermes_cli.update_host_obligation import clear_host_obligation

            clear_host_obligation()
        except Exception:
            # Import/env failure here must never error an unrelated test.
            pass

    _clear()
    yield
    _clear()


@pytest.fixture
def isolated_source_completion(monkeypatch):
    """Unit-test the completion tail in-process; real transport is tested separately."""
    from hermes_cli import update_cmd, update_completion

    monkeypatch.setattr("hermes_cli.source_build.build_update_products", lambda *a, **kw: None)
    monkeypatch.setattr("hermes_cli.venv_sync.publish_launchers", lambda *a: None)

    def complete(request):
        update_completion._complete_selected(request)
        return {"exit_code": 0, "receipt": update_completion._read_terminal_receipt(request),
                "windows_resume": request["windows_resume"]}

    monkeypatch.setattr(update_cmd, "run_completion", complete)


@pytest.fixture(autouse=True)
def _reset_prompt_toolkit_output_cache():
    """Clear prompt_toolkit's cached AppSession output around each CLI test.

    See the module docstring for the capsys/prompt_toolkit interaction this
    guards against.
    """

    def _clear() -> None:
        try:
            from prompt_toolkit.application.current import get_app_session

            get_app_session()._output = None
        except Exception:
            # prompt_toolkit not importable / internal shape changed — the
            # tests that rely on this simply keep their prior behavior.
            pass

    _clear()
    yield
    _clear()

@pytest.fixture
def probe_root(tmp_path):
    """A fixture checkout the installation launcher can boot from.

    ``runtime_command`` prepends the checkout root and runs ``import hermes_bootstrap``
    before the probe body, exactly as production does. Tests that point the import
    guard at a scratch tree need that module present, or the probe dies before its
    health marker — a developer venv whose editable ``.pth`` shadows the root hides
    the dependency, CI's clean environment does not.
    """
    (tmp_path / "hermes_bootstrap.py").write_text("", encoding="utf-8")
    return tmp_path
