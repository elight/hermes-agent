"""A Desktop session's lazily created row must get git_branch/git_repo_root (#108784).

``session.create`` runs ``_hydrate_session_cwd`` before any row exists, so its cwd claim is a no-op; the row lands
later on the first submit via ``_ensure_session_db_row``. Without a probe there, desktop rows kept NULL git metadata
and their sidebar lane fell back to a fake ``main`` label (#108694).
"""

from __future__ import annotations
import threading
import types
import pytest

import subprocess

from tests.fixtures.storage_read import session_row
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tui_gateway import server


def _threading_shim(thread_factory):
    """The ``threading`` namespace with ONLY ``Thread`` swapped for ``thread_factory``;
    every other attribute stays the real thing.

    Install this on the ``tui_gateway.server`` module — never on the SHARED
    ``threading`` module (t_b38f0229 recipe, carried to the siblings by
    t_1975c114): the first ``perf_telemetry.emit`` inside a global hijack
    window boots ``QueueListener.start()``, and an inline fake Thread runs the
    listener's forever dequeue loop on the test's main thread (the knob-on
    rc=124 hangs pinned in the t_1975c114 base census). Gateway-owned raw
    spawns resolve ``threading`` through ``server``'s globals
    (``method_ctx.bind_module`` rebinds the RPC bodies), so the
    server-namespace shim inlines exactly the spawns the old global hijack did.
    """
    return types.SimpleNamespace(**{**vars(threading), "Thread": thread_factory})


@pytest.fixture(autouse=True)
def _telemetry_off(monkeypatch):
    """Hermetic telemetry knob: the deployed gateway env exports
    HERMES_PERF_TELEMETRY=1 and every kanban worker shell inherits it, so
    "offline" must be a fixture guarantee, not runner luck (t_b38f0229 pin).
    """
    import perf_telemetry

    monkeypatch.setattr(perf_telemetry, "ENABLED", False)


def _inline_spawn_context_thread(target, *, name, daemon=True, args=(), kwargs=None):
    """Stand-in for ``agent.memory_provider.spawn_context_thread`` returning a
    thread that runs the body inline on the calling thread.

    ``session_lifecycle._start_session_work`` late-imports the real function, so
    patching the MODULE ATTRIBUTE takes effect (never the dotted-string form —
    the compat Finder makes it a silent no-op in a fresh process). The shared
    ``threading`` hijack this replaces inlined that spawn too; leaving it real
    makes a second ``prompt.submit`` observe ``running=True`` and answer
    ``queued`` (measured on t_1975c114). The inline body runs on the calling
    thread, so the real ``ctx_bound`` contextvars transfer is a no-op we skip.
    """
    return types.SimpleNamespace(
        name=name,
        daemon=daemon,
        start=lambda: target(*args, **(kwargs or {})),
        is_alive=lambda: False,
        join=lambda timeout=None: None,
    )


@pytest.fixture(autouse=True)
def _inline_turn_seam(monkeypatch):
    """Route gateway turn bodies (spawn_context_thread) inline — the seam half
    of the t_b38f0229 recipe, matching what the old global hijack inlined."""
    import agent.memory_provider as _memory_provider

    monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)


class _ImmediateThread:
    def __init__(self, *, target, **_kwargs):
        self._target = target

    def start(self):
        self._target()


def _master_repo(path):
    subprocess.run(["git", "init", "-q", "-b", "master", str(path)], check=True)
    return path


def _desktop_session(monkeypatch, tmp_path, cwd):
    db = storage_handle(tmp_path)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    resp = server.handle_request({
        "id": "1", "method": "session.create", "params": {"cols": 80, "source": "desktop", "cwd": str(cwd)},
    })
    sid = resp["result"]["session_id"]
    # Patched only after create: session.create starts real Timers (Thread subclasses).
    monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
    return db, sid, server._sessions[sid], resp["result"]["stored_session_id"]


def test_first_submit_row_records_git_branch_and_root(monkeypatch, tmp_path):
    repo = _master_repo(tmp_path / "repo")
    db, sid, session, key = _desktop_session(monkeypatch, tmp_path, repo)
    try:
        assert session_row(db, key) is None  # lazy: no row until the first submit
        assert server._ensure_session_db_row(session) is True
    finally:
        server._sessions.pop(sid, None)

    row = session_row(db, key)
    assert row["cwd"] == str(repo)
    assert row["git_branch"] == "master"
    assert row["git_repo_root"]


def test_row_git_probe_runs_once_per_session(monkeypatch, tmp_path):
    repo = _master_repo(tmp_path / "repo")
    db, sid, session, key = _desktop_session(monkeypatch, tmp_path, repo)
    probes = []
    real_branch = server.git_probe.branch
    monkeypatch.setattr(server.git_probe, "branch", lambda cwd: probes.append(cwd) or real_branch(cwd))
    try:
        for _ in range(3):  # prompt.submit re-calls the upsert every turn
            assert server._ensure_session_db_row(session) is True
    finally:
        server._sessions.pop(sid, None)

    assert probes == [str(repo)]
    assert session_row(db, key)["git_branch"] == "master"


def test_row_without_cwd_never_probes(monkeypatch, tmp_path):
    probes = []
    db, sid, session, key = _desktop_session(monkeypatch, tmp_path, tmp_path)
    monkeypatch.setattr(server.git_probe, "branch", lambda cwd: probes.append(cwd))
    session.update(cwd="", explicit_cwd=False)
    try:
        assert server._ensure_session_db_row(session) is True
    finally:
        server._sessions.pop(sid, None)

    assert not session_row(db, key)["cwd"]
    assert probes == []
