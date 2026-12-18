"""Gateway wiring for generation-scoped Git metadata publication."""

from __future__ import annotations
import threading
import pytest

import contextlib
import types

from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session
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


def test_cwd_claim_precedes_probe_and_generation_reaches_publish(monkeypatch):
    events = []

    class Sessions:
        def update_cwd(self, session_id, cwd):
            events.append(("claim", session_id, cwd))
            return 17

        def publish_git_metadata(
            self, session_id, cwd, generation, branch, root
        ):
            events.append(
                ("publish", session_id, cwd, generation, branch, root)
            )
            return True

    persistence = types.SimpleNamespace(sessions=Sessions())
    monkeypatch.setattr(server, "_get_db", lambda: object())
    monkeypatch.setattr(server, "_persistence_for", lambda _db: contextlib.nullcontext(persistence))
    monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
    monkeypatch.setattr(
        server.git_probe,
        "branch",
        lambda cwd: events.append(("probe", cwd)) or "feature",
    )
    monkeypatch.setattr(server.git_probe, "common_repo_root", lambda _cwd: "/repo")

    generation = server._persist_session_cwd_and_schedule_git_meta(
        {"session_key": "session"}, "/repo/worktree"
    )

    assert generation == 17
    assert events == [
        ("claim", "session", "/repo/worktree"),
        ("probe", "/repo/worktree"),
        (
            "publish",
            "session",
            "/repo/worktree",
            17,
            "feature",
            "/repo",
        ),
    ]


def test_missing_db_claim_never_starts_git_probe(monkeypatch):
    probed = []
    monkeypatch.setattr(server, "_get_db", lambda: None)
    monkeypatch.setattr(
        server.git_probe, "branch", lambda cwd: probed.append(cwd)
    )

    generation = server._persist_session_cwd_and_schedule_git_meta(
        {"session_key": "session"}, "/repo"
    )

    assert generation is None
    assert probed == []


def test_persisted_row_missing_git_metadata_is_enriched_on_hydration(monkeypatch, tmp_path):
    """A row that already carries its cwd but no git metadata is healed on resume (#108784).

    The lazy-row path enriches on the first submit, so this covers the OTHER way a row reaches
    hydration with a cwd and no branch: one written before the enrichment existed, or by a writer
    that stamped only the cwd. The row is built directly rather than through
    ``_ensure_session_db_row`` so the two paths stay independently covered.
    """
    db = open_persistence(profile_scope(home=tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    key = "desktop-session"
    seed_session(db, key, "desktop", model="test-model", cwd=str(repo))
    session = {
        "session_key": key,
        "source": "desktop",
        "cwd": str(repo),
        "explicit_cwd": True,
    }
    sid = "live-desktop-session"

    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
    monkeypatch.setattr(server.git_probe, "branch", lambda _cwd: "feature/session-metadata")
    monkeypatch.setattr(server.git_probe, "common_repo_root", lambda _cwd: str(repo))
    server._sessions[sid] = session
    try:
        assert session_row(db, key)["git_branch"] is None

        server._hydrate_session_cwd(sid, key, db, None)

        row = session_row(db, key)
        assert row["cwd"] == str(repo)
        assert row["git_branch"] == "feature/session-metadata"
        assert row["git_repo_root"] == str(repo)
    finally:
        server._sessions.pop(sid, None)
        db.close()
