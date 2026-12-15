"""``resume_trace`` (t_45e40e59): the phase split behind the ``session.resume`` p95 tail.

rpc_metrics proved resume pays its cost INSIDE the handler (queue~0), but nothing below the
handler named the phase — dedicated-store open, locate/guard reads, or the build. One ledger
row per resume: WARN past the slow threshold (the p95 forensics feed), DEBUG below it. The
cold path proves the row's shape; the live-reuse path proves ``path`` names the branch.
"""

import logging

import tui_gateway.methods_session as methods_session
import tui_gateway.server as srv


def _seam_fixtures(tmp_path, monkeypatch):
    """The resume handler's ambient seams (no agent build, no prompt side effects)."""
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_session

    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    db = open_persistence(profile_scope(home=home))
    seed_session(db, "traced-chat", "desktop")
    monkeypatch.setattr(srv, "_get_db", lambda: db)
    monkeypatch.setattr(srv, "_enable_gateway_prompts", lambda: None)
    monkeypatch.setattr(srv, "_schedule_agent_build", lambda *a, **k: None)
    monkeypatch.setattr(srv, "_schedule_session_cap_enforcement", lambda *a, **k: None)
    monkeypatch.setattr(srv, "_maybe_schedule_auto_continue", lambda *a, **k: None)
    monkeypatch.setattr(srv, "_stored_session_runtime_overrides", lambda _found: {})
    # Every resume on this row: the threshold reads through the server's globals once bound.
    monkeypatch.setattr(methods_session, "RESUME_TRACE_SLOW_MS", 0.0, raising=False)
    monkeypatch.setattr(srv, "RESUME_TRACE_SLOW_MS", 0.0, raising=False)
    return db


def _trace_rows(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("resume_trace")]


def test_a_slow_resume_logs_its_phase_split(tmp_path, monkeypatch, caplog):
    db = _seam_fixtures(tmp_path, monkeypatch)
    known = set(srv._sessions)
    try:
        with caplog.at_level(logging.WARNING):
            resp = srv._methods["session.resume"](1, {"session_id": "traced-chat"})
    finally:
        for sid in [s for s in srv._sessions if s not in known]:
            srv._sessions.pop(sid, None)
        db.close()

    assert "error" not in resp, resp
    rows = _trace_rows(caplog)
    assert len(rows) == 1, rows
    row = rows[0]
    assert "session=traced-chat" in row and "path=cold" in row
    for phase in ("open=", "locate=", "attach=", "build=", "total="):
        assert phase in row, row


def test_live_reuse_reports_its_own_path(tmp_path, monkeypatch, caplog):
    """The fast path is a branch worth naming: a reconnect that reused a live session must not
    read as a cold build in the tail forensics."""
    db = _seam_fixtures(tmp_path, monkeypatch)
    known = set(srv._sessions)
    try:
        with caplog.at_level(logging.WARNING):
            assert "error" not in srv._methods["session.resume"](1, {"session_id": "traced-chat"})
            resp = srv._methods["session.resume"](2, {"session_id": "traced-chat"})
    finally:
        for sid in [s for s in srv._sessions if s not in known]:
            srv._sessions.pop(sid, None)
        db.close()

    assert "error" not in resp, resp
    rows = _trace_rows(caplog)
    assert [row.split("path=")[1].split()[0] for row in rows] == ["cold", "live_reuse"], rows


def test_a_refused_resume_still_reports(tmp_path, monkeypatch, caplog):
    """The row is exactly what the failure forensics reads: a refusal (no build at all) still
    lands one WARN with the phases it did pay."""
    db = _seam_fixtures(tmp_path, monkeypatch)
    try:
        with caplog.at_level(logging.WARNING):
            resp = srv._methods["session.resume"](1, {"session_id": "no-such-chat"})
    finally:
        db.close()

    assert "error" in resp  # locate refuses an unknown session
    rows = _trace_rows(caplog)
    assert len(rows) == 1 and "path=error" in rows[0], rows
