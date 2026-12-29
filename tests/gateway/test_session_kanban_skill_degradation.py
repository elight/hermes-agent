"""Advisory lane skills vs pinned card skills; crash diagnostics reach the board.

Board-level proof for t_46dd2811. A reviewer profile that could not resolve the forced
``sdlc-review`` injection used to die ~17s after spawn with an EMPTY ``last_output`` and the
cause only in the profile's worker log (PR #89 QA: nine ``worker_lost -> crashed -> gave_up``
events on t_7ba31621 read as flaky infra). The frozen contract:

* the review lane's injected guidance skill is ADVISORY — absent means a degraded run with a
  board-visible ``worker_warning`` event, never a dead worker;
* a card-pinned skill stays the card author's demand — all-missing-and-nothing-loaded stays
  fatal, but the text names the identifiers and the profile;
* any crash the skill prelude still causes must land in ``worker_result.last_output``.
"""
import json
import os

import pytest

from gateway import session_kanban
from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect_closing

DONE = {"completed": True, "final_response": "reviewed"}


class _Agent:
    session_id = "s-skill-degradation"

    def __init__(self, results):
        self.results, self.calls = list(results), []

    def get_messages_as_conversation(self, _sid):
        return []

    def run_conversation(self, message, conversation_history=None, turn_author=None):
        self.calls.append(message)
        return self.results.pop(0)


def _claimed(tmp_path, monkeypatch, *, skills, advisory):
    """A bound worker claim plus the ``kanban_json`` context the owner froze for this attempt."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    kb.init_db()
    path = kb.kanban_db_path()
    with connect_closing(path) as conn:
        task_id = kb.create_task(conn, title="review the handoff", assignee="default")
        task = kb.claim_task(conn, task_id, claimer="private-host:owner")
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "worker_bound",
                             {"pid": os.getpid(), "claim_lock": task.claim_lock},
                             run_id=task.current_run_id)
    context = {"db": str(path), "board": "test", "task_id": task_id, "run_id": task.current_run_id,
               "claim_lock": task.claim_lock, "profile": "default", "skills": skills,
               "advisory_skills": advisory, "context": "", "goal_mode": False,
               "goal_max_turns": 2, "goal_text": "g"}
    frame = {"text": "run the review", "policy": {"kanban_json": json.dumps(context)}}
    return path, context, frame


def _preload(monkeypatch, loaded, missing):
    # _run_task_turns imports build_preloaded_skills_prompt at CALL time, so the patch is live.
    monkeypatch.setattr(
        "agent.skill_commands.build_preloaded_skills_prompt",
        lambda identifiers, task_id=None, **kw: ("", list(loaded), list(missing)))


def _events(path, kind):
    with connect_closing(path) as conn:
        rows = conn.execute(
            "SELECT run_id, payload FROM task_events WHERE kind=? ORDER BY id", (kind,)
        ).fetchall()
    return [(r["run_id"], json.loads(r["payload"] or "{}")) for r in rows]


# --- decision 1 + 3: card-pinned missing stays fatal, and says what and where ------------------

def test_missing_pinned_skill_raises_naming_identifiers_and_profile(tmp_path, monkeypatch):
    _path, context, frame = _claimed(tmp_path, monkeypatch, skills=["ghost-pinned"], advisory=[])
    _preload(monkeypatch, [], ["ghost-pinned"])
    with pytest.raises(ValueError) as raised:
        session_kanban._run_task_turns(_Agent([DONE]), frame, [], context)
    message = str(raised.value)
    assert message.startswith("kanban_skills_unavailable:")
    assert "skills=['ghost-pinned']" in message
    assert "profile=default" in message


def test_lane_injected_name_pinned_by_the_card_is_not_advisory(tmp_path, monkeypatch):
    """The same identifier is fatal when the CARD pinned it (advisory marks only the lane's
    injection) and advisory when the review lane injected it — decision 1's line, in one test."""
    _path, context, frame = _claimed(tmp_path, monkeypatch, skills=["sdlc-review"], advisory=[])
    _preload(monkeypatch, [], ["sdlc-review"])
    with pytest.raises(ValueError) as raised:
        session_kanban._run_task_turns(_Agent([DONE]), frame, [], context)
    assert "skills=['sdlc-review']" in str(raised.value)


def test_crash_diagnostic_reaches_worker_result_last_output(tmp_path, monkeypatch):
    """The core board-blindness defect: last_output was '' and the traceback lived only in the
    profile's worker log. A skill-prelude crash must now be readable on the board."""
    path, context, frame = _claimed(tmp_path, monkeypatch, skills=["ghost-pinned"], advisory=[])
    _preload(monkeypatch, [], ["ghost-pinned"])
    with pytest.raises(ValueError):
        session_kanban.run_worker_turns(_Agent([DONE]), frame, [])
    result = session_kanban.worker_result(path, context)
    assert result["exit_code"] == 1
    assert "kanban_skills_unavailable" in result["last_output"]
    assert "ghost-pinned" in result["last_output"]


# --- decision 2: the review lane degrades instead of dying --------------------------------------

def test_review_lane_without_sdlc_review_runs_degraded_with_warning(tmp_path, monkeypatch):
    path, context, frame = _claimed(
        tmp_path, monkeypatch, skills=["sdlc-review"], advisory=["sdlc-review"])
    _preload(monkeypatch, [], ["sdlc-review"])
    agent = _Agent([DONE])
    result = session_kanban.run_worker_turns(agent, frame, [])
    assert result is DONE
    assert session_kanban.worker_exit_code(path, context) == 0
    warnings = _events(path, "worker_warning")
    assert warnings == [(context["run_id"], {
        "reason": "advisory_skills_missing", "missing": ["sdlc-review"],
        "profile": "default", "claim_lock": context["claim_lock"]})]
    prompt = agent.calls[0]
    assert "sdlc-review" in prompt and "without them" in prompt.lower()
    assert "run the review" in prompt  # the review work itself still launched


def test_advisory_missing_beside_a_loaded_skill_still_records_degradation(tmp_path, monkeypatch):
    path, _context, frame = _claimed(
        tmp_path, monkeypatch, skills=["domain-specific-review", "sdlc-review"],
        advisory=["sdlc-review"])
    _preload(monkeypatch, ["domain-specific-review"], ["sdlc-review"])
    assert session_kanban.run_worker_turns(_Agent([DONE]), frame, []) is DONE
    assert _events(path, "worker_warning")  # degraded, and the board sees it


def test_no_warning_when_the_lane_skill_resolves(tmp_path, monkeypatch):
    path, _context, frame = _claimed(
        tmp_path, monkeypatch, skills=["sdlc-review"], advisory=["sdlc-review"])
    _preload(monkeypatch, ["sdlc-review"], [])
    assert session_kanban.run_worker_turns(_Agent([DONE]), frame, []) is DONE
    assert _events(path, "worker_warning") == []


# --- preserved semantics: partial load still runs (existing rule, not a degradation) ------------

def test_pinned_skill_missing_with_partial_load_keeps_running(tmp_path, monkeypatch):
    """Existing semantics PRESERVED deliberately: only ALL-missing-and-a-required-one-among-them
    is fatal; a missing pinned skill alongside one that loaded warns nothing and kills nothing."""
    path, _context, frame = _claimed(
        tmp_path, monkeypatch, skills=["ghost-pinned", "sdlc-review"], advisory=["sdlc-review"])
    _preload(monkeypatch, ["sdlc-review"], ["ghost-pinned"])
    assert session_kanban.run_worker_turns(_Agent([DONE]), frame, []) is DONE
    assert session_kanban.worker_exit_code(path, _context) == 0


# --- admission freezes the advisory mark ---------------------------------------------------------

def test_review_lane_admission_marks_injected_skill_advisory(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from contextlib import closing
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import SessionActor
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setattr("hermes_cli.profiles.resolve_profile_env",
                        lambda name: str(tmp_path) if name == "default" else str(tmp_path / name))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text("[project]\nname = \"task\"\n")
    kb.create_board("owned")
    with closing(connect(board="owned")) as conn:
        task_id = kb.create_task(conn, title="impl", assignee="default",
                                 workspace_kind="dir", workspace_path=str(workspace))
        kb.add_comment(conn, task_id, "fixture", "deliverable: none")  # clears the #89 handoff gate
        kb.recompute_ready(conn)
        task = kb.claim_task(conn, task_id)
        kb.request_review(conn, task_id, summary="implementation complete",
                          reviewer="default", expected_run_id=task.current_run_id)
        review_run = kb.claim_review_task(conn, task_id)
        assert review_run is not None
        actor = SessionActor("owner", str(tmp_path), frozenset({"session:create"}), "transport")
        connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)),
                                     actor=actor, native_owner=True)
        params = dict(board="owned", task_id=task_id, run_id=review_run.current_run_id,
                      claim_lock=review_run.claim_lock)
        from gateway.session_kanban import build_kanban_policy
        config = {"model": {"default": "m", "provider": "custom"}}
        policy, _secrets = build_kanban_policy(connection, params, config)
        context = json.loads(policy.kanban_json)
        assert context["skills"] == ["sdlc-review"]
        assert context["advisory_skills"] == ["sdlc-review"]


def test_implementation_lane_admission_records_no_advisory_skills(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from contextlib import closing
    from hermes_cli.kanban_db_connect import connect
    from gateway.session_contract import SessionActor
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setattr("hermes_cli.profiles.resolve_profile_env",
                        lambda name: str(tmp_path) if name == "default" else str(tmp_path / name))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text("[project]\nname = \"task\"\n")
    # create-time guard (t_f96d1f02): the default assignee's preload resolves against the
    # store-root skills dir, so seed the fixture skill the fake profile ships with.
    skill = tmp_path / "skills" / "domain-skill"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        "---\nname: domain-skill\ndescription: Domain fixture\n---\nBody.\n",
        encoding="utf-8",
    )
    kb.create_board("owned")
    with closing(connect(board="owned")) as conn:
        task_id = kb.create_task(conn, title="impl", assignee="default",
                                 workspace_kind="dir", workspace_path=str(workspace),
                                 skills=["domain-skill"])
        kb.recompute_ready(conn)
        task = kb.claim_task(conn, task_id)
        actor = SessionActor("owner", str(tmp_path), frozenset({"session:create"}), "transport")
        connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)),
                                     actor=actor, native_owner=True)
        params = dict(board="owned", task_id=task_id, run_id=task.current_run_id,
                      claim_lock=task.claim_lock)
        from gateway.session_kanban import build_kanban_policy
        config = {"model": {"default": "m", "provider": "custom"}}
        policy, _secrets = build_kanban_policy(connection, params, config)
        context = json.loads(policy.kanban_json)
        assert context["skills"] == ["domain-skill"]
        assert context["advisory_skills"] == []
