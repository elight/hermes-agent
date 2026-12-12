"""Kernel attach lineage (t_c02edf6e).

Artifacts staged by the kernel during ``complete_task`` / ``request_review``
must produce ``attached`` events bound to the run that staged them (the
t_5574320e handoff claim "same files attached" was unvalidatable against
kernel rows because every attach event carried run_id NULL), and every staged
blob must carry its sha256 so byte-corruption is visible without a manual
diff against an out-of-band copy.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _running_task(conn) -> tuple[str, int]:
    tid = kb.create_task(conn, title="stage", assignee="coder")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    return tid, kb._current_run_id(conn, tid)


def _managed_workspace(monkeypatch, tmp_path):
    """Pretend the task's workspace is a managed scratch dir under tmp_path —
    the only shape ``_persist_scratch_completion_artifacts`` copies from."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(kb, "_scratch_workspace", lambda conn, task_id: ws)
    monkeypatch.setattr(kb, "_managed_scratch_path_info", lambda p: (True, "default"))
    return ws


def _attached_events(conn, tid):
    return [e for e in kb.list_events(conn, tid) if e.kind == "attached"]


def test_completion_staged_artifact_binds_to_run_and_hashes(tmp_path, monkeypatch, conn):
    tid, run_id = _running_task(conn)
    assert run_id is not None
    ws = _managed_workspace(monkeypatch, tmp_path)
    report = ws / "report.txt"
    body = b"kernel staged artifact\n"
    report.write_bytes(body)

    assert kb.complete_task(
        conn, tid, result="done", metadata={"artifacts": [str(report)]},
    ) is True

    events = _attached_events(conn, tid)
    assert len(events) == 1, events
    assert events[0].run_id == run_id, (
        "kernel-staged attach must be attributed to the completing run, "
        "not left NULL like an out-of-band write")

    atts = kb.list_attachments(conn, tid)
    assert [a.filename for a in atts] == ["report.txt"]
    assert atts[0].content_hash == hashlib.sha256(body).hexdigest()


def test_request_review_staged_artifact_binds_to_run(tmp_path, monkeypatch, conn):
    tid, run_id = _running_task(conn)
    ws = _managed_workspace(monkeypatch, tmp_path)
    chart = ws / "chart.png"
    body = b"\x89PNG fake bytes\n"
    chart.write_bytes(body)

    ok, detail = kb.request_review(
        conn, tid, summary="ready", metadata={"artifacts": [str(chart)]},
        with_reason=True,
    )
    assert ok is True, detail

    events = _attached_events(conn, tid)
    assert len(events) == 1, events
    assert events[0].run_id == run_id

    atts = kb.list_attachments(conn, tid)
    assert atts[0].uploaded_by == "kanban_request_review"
    assert atts[0].content_hash == hashlib.sha256(body).hexdigest()


def test_completion_without_run_leaves_attach_run_id_null(tmp_path, monkeypatch, conn):
    """A never-claimed task completed manually has no run to attribute —
    stay NULL; the hash still lands."""
    tid = kb.create_task(conn, title="manual-done", assignee="coder")
    ws = _managed_workspace(monkeypatch, tmp_path)
    note = ws / "note.md"
    note.write_bytes(b"# done\n")

    assert kb.complete_task(
        conn, tid, result="done", metadata={"artifacts": [str(note)]},
    ) is True

    events = _attached_events(conn, tid)
    assert [e.run_id for e in events] == [None]
    assert kb.list_attachments(conn, tid)[0].content_hash == \
        hashlib.sha256(b"# done\n").hexdigest()
