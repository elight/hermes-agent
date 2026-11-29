"""Kernel Deliverable gate: ``complete_task`` / ``request_review`` refuse a
transition with no durable work product (attachments, run-window commits, a PR
URL, created cards) unless a ``deliverable: none`` sentinel is on the card, or
every entry of a declared ``deliverables:`` manifest verifies.
"""

from __future__ import annotations

import json
import subprocess
import time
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


def _running_task(conn, *, body="do the thing", title="demo") -> str:
    tid = kb.create_task(conn, title=title, body=body, assignee="coder")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    return tid


def _attach(conn, tid, name, *, at=None):
    conn.execute(
        "INSERT INTO task_attachments (task_id, filename, stored_path, size, uploaded_by, created_at) "
        "VALUES (?, ?, ?, 1, 'worker', ?)",
        (tid, name, f"/tmp/{name}", at if at is not None else int(time.time())),
    )
    conn.commit()


def _comment(conn, tid, body, author="worker", at=None):
    conn.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (tid, author, body, at if at is not None else int(time.time())),
    )
    conn.commit()


def _git_repo(path: Path, files: dict[str, str]) -> Path:
    """Init a repo at *path* and commit *files*; returns the repo path."""
    path.mkdir(parents=True, exist_ok=True)
    run = lambda *a: subprocess.run(a, cwd=path, check=True, capture_output=True)
    run("git", "init", "-b", "main")
    run("git", "config", "user.email", "t@t")
    run("git", "config", "user.name", "t")
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content)
    run("git", "add", "-A")
    run("git", "commit", "-m", "work")
    return path


def _set_workspace(conn, tid, repo: Path):
    conn.execute("UPDATE tasks SET workspace_path = ? WHERE id = ?", (str(repo), tid))
    conn.commit()


def _kinds(conn, tid):
    return [r["kind"] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,)).fetchall()]


def _run_metadata(conn, tid):
    run = kb.latest_run(conn, tid)
    md = run.metadata if run else None
    if not md:
        return {}
    return md if isinstance(md, dict) else json.loads(md)


# --- floor check -----------------------------------------------------------

def test_refuse_when_bare(conn):
    tid = _running_task(conn)
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="all done, trust me")
    assert kb.get_task(conn, tid).status == "running"
    kinds = _kinds(conn, tid)
    assert "completion_blocked_no_deliverable" in kinds
    assert "completed" not in kinds
    # The run is NOT closed by a refusal — retry stays on the same run.
    assert conn.execute("SELECT ended_at FROM tasks t JOIN task_runs r ON r.id = t.current_run_id "
                        "WHERE t.id = ?", (tid,)).fetchone()["ended_at"] is None


def test_request_review_refused_when_bare(conn):
    tid = _running_task(conn)
    with pytest.raises(kb.NoDeliverableError):
        kb.request_review(conn, tid, summary="please review", reviewer="levi")
    assert kb.get_task(conn, tid).status == "running"
    assert "review_request_blocked_no_deliverable" in _kinds(conn, tid)


def test_refusal_message_teaches_the_rule(conn):
    tid = _running_task(conn)
    with pytest.raises(kb.NoDeliverableError) as ei:
        kb.complete_task(conn, tid, result="done")
    msg = str(ei.value)
    assert "kanban_attach" in msg
    assert "deliverable: none" in msg
    assert "no state change" in msg.lower() or "nothing changed" in msg.lower()


def test_pass_with_attachment(conn):
    tid = _running_task(conn)
    _attach(conn, tid, "report.pdf")
    assert kb.complete_task(conn, tid, result="done") is True


def test_attachment_outside_run_window_does_not_count(conn):
    tid = _running_task(conn)
    run_started = conn.execute(
        "SELECT started_at FROM task_runs WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
        (tid,)).fetchone()["started_at"]
    _attach(conn, tid, "stale.pdf", at=run_started - 10)
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="done")


def test_pass_with_commit(conn, tmp_path):
    tid = _running_task(conn)
    repo = _git_repo(tmp_path / "ws", {"docs/shape.md": "v5"})
    _set_workspace(conn, tid, repo)
    assert kb.request_review(conn, tid, summary="review please", reviewer="levi") is True
    assert kb.get_task(conn, tid).status == "review"


def test_old_commit_does_not_count(conn, tmp_path):
    tid = _running_task(conn)
    repo = tmp_path / "ws"
    repo.mkdir()
    run = lambda *a: subprocess.run(a, cwd=repo, check=True, capture_output=True)
    run("git", "init", "-b", "main")
    run("git", "config", "user.email", "t@t")
    run("git", "config", "user.name", "t")
    (repo / "old.md").write_text("old")
    env = {"GIT_AUTHOR_DATE": "2020-01-01T00:00:00+0000", "GIT_COMMITTER_DATE": "2020-01-01T00:00:00+0000",
           "PATH": __import__("os").environ["PATH"], "HOME": str(tmp_path)}
    run("git", "add", "-A")
    subprocess.run(["git", "commit", "-m", "old"], cwd=repo, check=True, capture_output=True, env=env)
    _set_workspace(conn, tid, repo)
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="done")


def test_pass_with_pr_url_in_comment(conn):
    tid = _running_task(conn)
    _comment(conn, tid, "Filed https://github.com/acme/repo/pull/12 for review")
    assert kb.complete_task(conn, tid, result="done") is True


def test_pass_with_pr_url_in_metadata(conn):
    tid = _running_task(conn)
    assert kb.complete_task(
        conn, tid, summary="shipped the fix",
        metadata={"published_pr": "https://github.com/acme/repo/pull/7"}) is True


def test_pass_with_sentinel_in_body(conn):
    tid = _running_task(conn, body="Ruling: reject the vendor change.\ndeliverable: none")
    assert kb.complete_task(conn, tid, result="ruled") is True


def test_pass_with_sentinel_in_comment(conn):
    tid = _running_task(conn)
    _comment(conn, tid, "deliverable: none")  # the comment's whole line is the sentinel
    assert kb.complete_task(conn, tid, result="ruled") is True


def test_body_quoting_the_rule_is_refused(conn):
    # Review round 2, F1: the escape hatch must not open for prose that
    # QUOTES the rule — this is exactly the card-body sentence that used to
    # walk a zero-work-product run straight through the gate.
    tid = _running_task(conn, body=(
        "Per the Deliverable Rule, attach it or add a `deliverable: none` "
        "comment if this card produces nothing shareable."))
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="all done, trust me")


def test_inline_sentinel_in_comment_is_refused(conn):
    tid = _running_task(conn)
    _comment(conn, tid, "decision-only card — deliverable: none")
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="ruled")


def test_fenced_sentinel_does_not_count(conn):
    tid = _running_task(conn, body="Ruling example:\n\n```\ndeliverable: none\n```\n")
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="ruled")


def test_pass_with_declared_artifacts(tmp_path, conn):
    # F4: metadata["artifacts"] files are staged INSIDE the completion txn —
    # the gate must recognize a declared existing file at declaration time.
    # (The kernel only COPIES scratch-workspace files to attachments; a file
    # elsewhere is still a durable product, so the gate pass is the promise.)
    tid = _running_task(conn)
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF-1.4 fake")
    assert kb.complete_task(
        conn, tid, result="done", metadata={"artifacts": [str(report)]}) is True


def test_declared_artifacts_none_exist_still_refused(conn):
    tid = _running_task(conn)
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="done",
                         metadata={"artifacts": ["/nonexistent/report.pdf"]})


def test_manifest_attach_satisfied_by_declared_artifact(tmp_path, conn):
    tid = _running_task(conn, body="```\ndeliverables:\n  attach: report.pdf\n```\n")
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF-1.4 fake")
    assert kb.complete_task(
        conn, tid, result="done", metadata={"artifacts": [str(report)]}) is True


def test_pass_with_created_cards_param(conn):
    tid = _running_task(conn)
    child = kb.create_task(
        conn, title="child", assignee="coder", created_by="coder", creator_task_id=tid)
    assert kb.complete_task(conn, tid, result="decomposed", created_cards=[child]) is True


def test_pass_with_created_cards_in_db(conn):
    tid = _running_task(conn)
    kb.create_task(conn, title="child", assignee="coder", creator_task_id=tid)
    assert kb.complete_task(conn, tid, result="decomposed") is True


def test_retry_after_refusal_succeeds(conn):
    tid = _running_task(conn)
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="done")
    _attach(conn, tid, "report.pdf")
    assert kb.complete_task(conn, tid, result="done") is True
    assert kb.get_task(conn, tid).status == "done"


def test_force_skips_gate(conn):
    tid = _running_task(conn)
    assert kb.complete_task(conn, tid, result="operator override", force=True) is True


def test_review_approval_exempt(conn):
    tid = _running_task(conn)
    assert kb.request_review(conn, tid, summary="please look", reviewer="levi", force=True) is True
    assert kb.get_task(conn, tid).status == "review"
    # Human approval from `review` carries no new deliverable — must stay allowed.
    assert kb.complete_task(conn, tid) is True


def test_reviewer_approval_exempt_after_claim(conn):
    # Review round 2, F3: the DISPATCHED reviewer is the common path, and
    # claim_review_task flips review->running before they complete — the live
    # status lies. The claimed event's source_status must carry the exemption.
    tid = _running_task(conn)
    assert kb.request_review(conn, tid, summary="please look", reviewer="levi", force=True) is True
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    claimed = kb.get_task(conn, tid)
    assert claimed is not None and claimed.status == "running"  # live status no longer says review
    assert kb.complete_task(conn, tid, result="Reviewed and approved") is True
    done = kb.get_task(conn, tid)
    assert done is not None and done.status == "done"


def test_reviewer_exemption_does_not_leak_to_next_run(conn):
    # After a request_changes cycle the implementer's NEW run was not claimed
    # from review — the exemption must not follow the card across runs.
    tid = _running_task(conn)
    assert kb.request_review(conn, tid, summary="please look", reviewer="levi", force=True) is True
    assert kb.claim_review_task(conn, tid, claimer=kb._claimer_id()) is not None
    ok, _ = kb.request_changes(conn, tid, reason="rework needed")
    assert ok is True
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id()) is not None
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="done, trust me")


# --- manifest --------------------------------------------------------------

_MANIFEST_BODY = """Implement shape v5.

```
deliverables:
  commit: docs/shape.md
  attach: shape-report.pdf
```
"""


def test_manifest_all_entries_verify(conn, tmp_path):
    tid = _running_task(conn, body=_MANIFEST_BODY)
    repo = _git_repo(tmp_path / "ws", {"docs/shape.md": "v5"})
    _set_workspace(conn, tid, repo)
    _attach(conn, tid, "shape-report.pdf")
    assert kb.complete_task(conn, tid, result="done") is True


def test_manifest_missing_entry_refuses_and_names_it(conn, tmp_path):
    tid = _running_task(conn, body=_MANIFEST_BODY)
    repo = _git_repo(tmp_path / "ws", {"docs/shape.md": "v5"})
    _set_workspace(conn, tid, repo)
    with pytest.raises(kb.NoDeliverableError) as ei:
        kb.complete_task(conn, tid, result="done")
    assert "shape-report.pdf" in str(ei.value)
    assert kb.get_task(conn, tid).status == "running"


def test_manifest_commit_entry_names_failure(conn, tmp_path):
    tid = _running_task(conn, body="```\ndeliverables:\n  commit: docs/missing.md\n```\n")
    repo = _git_repo(tmp_path / "ws", {"docs/other.md": "x"})
    _set_workspace(conn, tid, repo)
    with pytest.raises(kb.NoDeliverableError) as ei:
        kb.complete_task(conn, tid, result="done")
    assert "docs/missing.md" in str(ei.value)


def test_manifest_from_comment(conn, tmp_path):
    tid = _running_task(conn)
    repo = _git_repo(tmp_path / "ws", {"docs/shape.md": "v5"})
    _set_workspace(conn, tid, repo)
    _comment(conn, tid, "Amendment, add this product:\n\n```\ndeliverables:\n  commit: docs/shape.md\n```")
    assert kb.request_review(conn, tid, summary="done", reviewer="levi") is True


def test_manifest_attachment_matches_collision_rename(conn, tmp_path):
    tid = _running_task(conn, body="```\ndeliverables:\n  attach: report.pdf\n```\n")
    _attach(conn, tid, "report_1.pdf")  # kernel collision rename of report.pdf
    assert kb.complete_task(conn, tid, result="done") is True


def test_sentinel_does_not_override_failed_manifest(conn):
    tid = _running_task(conn,
                       body="```\ndeliverables:\n  attach: thing.pdf\n```\ndeliverable: none\n")
    with pytest.raises(kb.NoDeliverableError):
        kb.complete_task(conn, tid, result="done")


def test_unfenced_manifest_is_prose_not_contract(conn):
    # Review round 2, F2: this card's design discussion quotes Evan's example
    # block as unfenced prose. Quoting the shape of a manifest must never make
    # a card contract-bound to deliverables it never promised — the floor
    # decides, and a floor signal still passes.
    tid = _running_task(conn, body=(
        "Declare deliverables in the body as a fenced block, e.g.\n\n"
        "deliverables:\n"
        "  commit: docs/marisa/shape-v5.md\n"
        "  attach: marisa-hermes-shape-v5.pdf\n\n"
        "Kernel behavior then verifies every entry.\n"))
    with pytest.raises(kb.NoDeliverableError) as ei:
        kb.complete_task(conn, tid, result="done")
    assert "no durable work product" in str(ei.value)      # floor verdict
    assert "shape-v5" not in str(ei.value)                  # never read as manifest
    _comment(conn, tid, "Filed https://github.com/acme/repo/pull/3")
    assert kb.complete_task(conn, tid, result="done") is True


def test_unfenced_manifest_head_does_not_skip_the_floor(conn):
    # An unfenced head must not short-circuit the floor into a manifest
    # refusal: the card below has a real product and must pass.
    tid = _running_task(conn, body="deliverables:\n  attach: never-declared.pdf\n")
    _attach(conn, tid, "real-report.pdf")
    assert kb.complete_task(conn, tid, result="done") is True


def test_manifest_passes_no_warning_field(conn, tmp_path):
    tid = _running_task(conn, body="```\ndeliverables:\n  attach: report.pdf\n```\n")
    _attach(conn, tid, "report.pdf")
    assert kb.complete_task(conn, tid, result="done") is True
    assert "deliverables_warning" not in _run_metadata(conn, tid)


def test_no_manifest_floor_pass_records_warning(conn):
    tid = _running_task(conn)
    _attach(conn, tid, "report.pdf")
    assert kb.complete_task(conn, tid, result="done") is True
    assert _run_metadata(conn, tid).get("deliverables_warning") == "no manifest"
