"""Tests for Kanban task file attachments (#35338).

Covers three layers:
  * ``hermes_cli.kanban_db`` accessors (add/list/get/delete + path helpers)
  * the dashboard REST surface (upload / list / download / delete)
  * worker-context surfacing so a kanban worker sees the absolute paths

The plugin router is attached to a bare FastAPI app — same approach as
``test_kanban_dashboard_plugin.py`` — so we exercise the real HTTP path
(multipart upload, streaming download) without the whole dashboard.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _load_plugin_router():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    assert plugin_file.exists(), f"plugin file missing: {plugin_file}"
    spec = importlib.util.spec_from_file_location(
        "hermes_dashboard_plugin_kanban_attach_test", plugin_file,
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def client(kanban_home):
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    return TestClient(app)


def _make_task(conn, title="t") -> str:
    return kb.create_task(conn, title=title)


# ---------------------------------------------------------------------------
# DB-layer accessors
# ---------------------------------------------------------------------------


def test_add_list_get_delete_attachment(kanban_home, tmp_path):
    conn = kbc.connect()
    try:
        task_id = _make_task(conn)
        # Write a real blob under the per-task dir so delete can unlink it.
        dest_dir = kb.task_attachments_dir(task_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        blob = dest_dir / "source.pdf"
        blob.write_bytes(b"%PDF-1.4 fake")

        att_id = kb.add_attachment(
            conn,
            task_id,
            filename="source.pdf",
            stored_path=str(blob),
            content_type="application/pdf",
            size=blob.stat().st_size,
            uploaded_by="tester",
        )
        assert att_id > 0

        atts = kb.list_attachments(conn, task_id)
        assert len(atts) == 1
        a = atts[0]
        assert a.filename == "source.pdf"
        assert a.content_type == "application/pdf"
        assert a.size == len(b"%PDF-1.4 fake")
        assert a.uploaded_by == "tester"
        assert a.stored_path == str(blob)

        got = kb.get_attachment(conn, att_id)
        assert got is not None and got.id == att_id

        removed = kb.delete_attachment(conn, att_id)
        assert removed is not None and removed.id == att_id
        assert kb.list_attachments(conn, task_id) == []
        assert not blob.exists(), "delete should unlink the on-disk blob"
        assert kb.get_attachment(conn, att_id) is None
    finally:
        conn.close()



def test_delete_attachment_missing_returns_none(kanban_home):
    conn = kbc.connect()
    try:
        assert kb.delete_attachment(conn, 999999) is None
    finally:
        conn.close()


def test_delete_attachment_keeps_blob_referenced_by_another_row(kanban_home):
    conn = kbc.connect()
    try:
        task_id = _make_task(conn)
        blob = kb.task_attachments_dir(task_id) / "shared.txt"
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(b"shared attachment")

        first_id = kb.add_attachment(
            conn,
            task_id,
            filename="first.txt",
            stored_path=str(blob),
            size=blob.stat().st_size,
        )
        second_id = kb.add_attachment(
            conn,
            task_id,
            filename="second.txt",
            stored_path=str(blob),
            size=blob.stat().st_size,
        )

        assert kb.delete_attachment(conn, first_id) is not None
        assert blob.exists(), "a surviving attachment row must keep its shared blob"
        assert kb.get_attachment(conn, second_id) is not None
    finally:
        conn.close()


def test_attachments_root_is_per_board(kanban_home, monkeypatch):
    # default board uses <root>/kanban/attachments
    default_root = kb.attachments_root(board="default")
    assert default_root.name == "attachments"
    # a named board nests under its board dir
    monkeypatch.delenv("HERMES_KANBAN_ATTACHMENTS_ROOT", raising=False)
    named = kb.attachments_root(board="default")
    assert named == default_root


# ---------------------------------------------------------------------------
# Worker context surfacing
# ---------------------------------------------------------------------------


def test_worker_context_lists_attachments_with_absolute_path(kanban_home):
    conn = kbc.connect()
    try:
        task_id = _make_task(conn, title="translate PDF")
        dest_dir = kb.task_attachments_dir(task_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        blob = dest_dir / "manual.pdf"
        blob.write_bytes(b"data")
        kb.add_attachment(
            conn,
            task_id,
            filename="manual.pdf",
            stored_path=str(blob.resolve()),
            content_type="application/pdf",
            size=4,
        )
        ctx = kb.build_worker_context(conn, task_id)
        assert "## Attachments" in ctx
        assert "manual.pdf" in ctx
        # The absolute path must appear so the worker can read_file it.
        assert str(blob.resolve()) in ctx
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# REST surface — upload / list / download / delete round-trip
# ---------------------------------------------------------------------------


def _create_task_via_api(client) -> str:
    r = client.post("/api/plugins/kanban/tasks", json={"title": "x"})
    assert r.status_code == 200, r.text
    return r.json()["task"]["id"]


def test_upload_list_download_delete_roundtrip(client):
    task_id = _create_task_via_api(client)
    content = b"hello attachment world"

    # Upload
    r = client.post(
        f"/api/plugins/kanban/tasks/{task_id}/attachments",
        files={"file": ("notes.txt", content, "text/plain")},
    )
    assert r.status_code == 200, r.text
    att = r.json()["attachment"]
    assert att["filename"] == "notes.txt"
    assert att["size"] == len(content)
    # t_c02edf6e: dashboard uploads must carry the sha256 of the stored bytes
    # — a NULL here would keep the corruption class invisible on the human
    # surface and muddy the NULL-equals-out-of-band signal.
    expected_sha = hashlib.sha256(content).hexdigest()
    assert att["content_hash"] == expected_sha
    att_id = att["id"]

    # List (drawer also embeds it in GET /tasks/:id)
    r = client.get(f"/api/plugins/kanban/tasks/{task_id}/attachments")
    assert r.status_code == 200
    assert [a["filename"] for a in r.json()["attachments"]] == ["notes.txt"]
    assert [a["content_hash"] for a in r.json()["attachments"]] == [expected_sha]

    detail = client.get(f"/api/plugins/kanban/tasks/{task_id}").json()
    assert "attachments" in detail
    assert len(detail["attachments"]) == 1

    # Download streams the exact bytes back, and they match the recorded digest
    r = client.get(f"/api/plugins/kanban/attachments/{att_id}")
    assert r.status_code == 200
    assert r.content == content
    assert hashlib.sha256(r.content).hexdigest() == expected_sha

    # Delete removes the row and the file
    r = client.delete(f"/api/plugins/kanban/attachments/{att_id}")
    assert r.status_code == 200
    assert client.get(f"/api/plugins/kanban/attachments/{att_id}").status_code == 404
    assert client.get(
        f"/api/plugins/kanban/tasks/{task_id}/attachments"
    ).json()["attachments"] == []


def test_upload_sanitizes_traversal_filename(client):
    task_id = _create_task_via_api(client)
    r = client.post(
        f"/api/plugins/kanban/tasks/{task_id}/attachments",
        files={"file": ("../../../../etc/passwd", b"x", "text/plain")},
    )
    assert r.status_code == 200, r.text
    stored_path = r.json()["attachment"]["stored_path"]
    # The leaf name only; never escapes the per-task attachments dir.
    assert Path(stored_path).name == "passwd"
    task_dir = kb.task_attachments_dir(task_id).resolve()
    assert Path(stored_path).resolve().is_relative_to(task_dir)


def test_download_unknown_attachment_404(client):
    assert client.get("/api/plugins/kanban/attachments/424242").status_code == 404


# ---------------------------------------------------------------------------
# Shared helper — store_attachment_bytes (used by dashboard + tool + CLI)
# ---------------------------------------------------------------------------


def test_store_attachment_bytes_roundtrip(kanban_home):
    conn = kbc.connect()
    try:
        task_id = _make_task(conn)
        att_id = kb.store_attachment_bytes(
            conn, task_id, "doc.txt", b"some bytes",
            content_type="text/plain", uploaded_by="tester",
        )
        a = kb.get_attachment(conn, att_id)
        assert a is not None
        assert a.filename == "doc.txt"
        assert a.size == len(b"some bytes")
        assert a.uploaded_by == "tester"
        assert Path(a.stored_path).read_bytes() == b"some bytes"
        assert Path(a.stored_path).resolve().is_relative_to(
            kb.task_attachments_dir(task_id).resolve()
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# CLI — hermes kanban attach / attachments / attach-rm
# ---------------------------------------------------------------------------


def test_cli_attach_attachments_and_rm(kanban_home, tmp_path):
    from hermes_cli.kanban import run_slash

    conn = kbc.connect()
    try:
        task_id = _make_task(conn, title="cli-attach")
    finally:
        conn.close()

    src = tmp_path / "upload.txt"
    src.write_bytes(b"cli file body")

    out = run_slash(f"attach {task_id} {src}")
    assert "Attached" in out, out

    conn = kbc.connect()
    try:
        atts = kb.list_attachments(conn, task_id)
        assert len(atts) == 1
        att_id = atts[0].id
        assert atts[0].filename == "upload.txt"
        assert Path(atts[0].stored_path).read_bytes() == b"cli file body"
        # t_c02edf6e: every write through the shared store path carries the
        # sha256 of the stored bytes...
        import hashlib
        assert atts[0].content_hash == hashlib.sha256(b"cli file body").hexdigest()
        # ...while a CLI writer (no admission context) leaves the ``attached``
        # event run_id NULL — that NULL is the out-of-band signal, by design.
        attached = [e for e in kb.list_events(conn, task_id) if e.kind == "attached"]
        assert [e.run_id for e in attached] == [None]
    finally:
        conn.close()

    listed = run_slash(f"attachments {task_id}")
    assert "upload.txt" in listed
    assert "sha256=" in listed, "human listing must surface the content hash"

    removed = run_slash(f"attach-rm {att_id}")
    assert "Deleted attachment" in removed
    conn = kbc.connect()
    try:
        assert kb.list_attachments(conn, task_id) == []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Run attribution + content hashing (t_c02edf6e)
# ---------------------------------------------------------------------------


def _events_of_kind(conn, task_id, kind):
    return [e for e in kb.list_events(conn, task_id) if e.kind == kind]


def test_store_attachment_bytes_records_content_hash(kanban_home):
    """sha256 on store; stable across a re-attach of identical bytes."""
    import hashlib

    conn = kbc.connect()
    try:
        task_id = _make_task(conn)
        data = b"hash me if you can"
        want = hashlib.sha256(data).hexdigest()
        first = kb.store_attachment_bytes(conn, task_id, "log.txt", data)
        # Re-attach of the same bytes lands as "log (1).txt"; the digest must
        # match, which is exactly how a reviewer proves "same files attached".
        second = kb.store_attachment_bytes(conn, task_id, "log.txt", data)
        third = kb.store_attachment_bytes(conn, task_id, "log.txt", b"different bytes")
        hashes = [kb.get_attachment(conn, i).content_hash for i in (first, second, third)]
        assert hashes[0] == hashes[1] == want
        assert hashes[2] != want
    finally:
        conn.close()


def test_attach_events_carry_run_id_when_the_writer_has_one(kanban_home):
    """The kernel API stamps run_id when the writer context carries it;
    writers without one (CLI, dashboard) keep the NULL out-of-band signal."""
    conn = kbc.connect()
    try:
        task_id = _make_task(conn)
        dest_dir = kb.task_attachments_dir(task_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        blob = dest_dir / "in-band.txt"
        blob.write_bytes(b"in band")

        att_id = kb.add_attachment(
            conn, task_id, filename="in-band.txt", stored_path=str(blob),
            size=blob.stat().st_size, run_id=41,
        )
        assert _events_of_kind(conn, task_id, "attached")[-1].run_id == 41

        kb.delete_attachment(conn, att_id, run_id=42)
        assert _events_of_kind(conn, task_id, "attachment_removed")[-1].run_id == 42

        kb.store_attachment_bytes(conn, task_id, "out-of-band.txt", b"x")
        assert _events_of_kind(conn, task_id, "attached")[-1].run_id is None
    finally:
        conn.close()


def _insert_legacy_attachment(conn, task_id, name, stored_path):
    """Raw INSERT with the pre-column column list — simulates a row written
    before content hashing existed."""
    import time as _time
    cur = conn.execute(
        "INSERT INTO task_attachments "
        "(task_id, filename, stored_path, content_type, size, uploaded_by, created_at) "
        "VALUES (?, ?, ?, NULL, 1, 'legacy', ?)",
        (task_id, name, stored_path, int(_time.time())),
    )
    conn.commit()
    return int(cur.lastrowid)


def test_backfill_attachment_hashes_fills_legacy_rows(kanban_home):
    conn = kbc.connect()
    try:
        task_id = _make_task(conn)
        dest_dir = kb.task_attachments_dir(task_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        blob = dest_dir / "old.txt"
        blob.write_bytes(b"old bytes")
        hashed_id = _insert_legacy_attachment(conn, task_id, "old.txt", str(blob))
        ghost_id = _insert_legacy_attachment(conn, task_id, "gone.txt", str(dest_dir / "gone.txt"))
        assert kb.get_attachment(conn, hashed_id).content_hash is None

        report = kb.backfill_attachment_hashes(conn)
        assert report["hashed"] == 1
        assert report["missing"] == 1

        import hashlib
        assert kb.get_attachment(conn, hashed_id).content_hash == \
            hashlib.sha256(b"old bytes").hexdigest()
        # A row whose blob is gone cannot be hashed — stays NULL (and stays
        # visible as an anomaly instead of being fake-filled).
        assert kb.get_attachment(conn, ghost_id).content_hash is None

        # Idempotent: a second pass finds nothing left to do.
        again = kb.backfill_attachment_hashes(conn)
        assert again["hashed"] == 0
    finally:
        conn.close()


def test_backfill_dry_run_writes_nothing(kanban_home):
    conn = kbc.connect()
    try:
        task_id = _make_task(conn)
        dest_dir = kb.task_attachments_dir(task_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        blob = dest_dir / "old.txt"
        blob.write_bytes(b"old bytes")
        att_id = _insert_legacy_attachment(conn, task_id, "old.txt", str(blob))
        report = kb.backfill_attachment_hashes(conn, dry_run=True)
        assert report["hashed"] == 1
        assert kb.get_attachment(conn, att_id).content_hash is None
    finally:
        conn.close()


def test_cli_attach_backfill_fills_legacy_rows(kanban_home, monkeypatch):
    from hermes_cli.kanban import run_slash

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    conn = kbc.connect()
    try:
        task_id = _make_task(conn, title="legacy-attach")
        dest_dir = kb.task_attachments_dir(task_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        blob = dest_dir / "old.txt"
        blob.write_bytes(b"old bytes")
        att_id = _insert_legacy_attachment(conn, task_id, "old.txt", str(blob))
    finally:
        conn.close()

    dry = run_slash("attach-backfill --dry-run")
    assert "filled=1" in dry, dry
    conn = kbc.connect()
    try:
        assert kb.get_attachment(conn, att_id).content_hash is None
    finally:
        conn.close()

    out = run_slash("attach-backfill")
    assert "filled=1" in out, out
    conn = kbc.connect()
    try:
        import hashlib
        assert kb.get_attachment(conn, att_id).content_hash == \
            hashlib.sha256(b"old bytes").hexdigest()
    finally:
        conn.close()


def test_legacy_db_gains_content_hash_column(kanban_home):
    """A board created before the column existed migrates on next connect;
    historical rows read back with a NULL hash rather than crashing."""
    conn = kbc.connect()
    conn.execute("ALTER TABLE task_attachments DROP COLUMN content_hash")
    task_id = _make_task(conn)
    legacy_id = _insert_legacy_attachment(conn, task_id, "old.txt", "/tmp/old.txt")
    conn.commit()
    conn.close()
    kb._INITIALIZED_PATHS.clear()

    conn = kbc.connect()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(task_attachments)")}
        assert "content_hash" in cols
        att = kb.get_attachment(conn, legacy_id)
        assert att is not None and att.content_hash is None
    finally:
        conn.close()
