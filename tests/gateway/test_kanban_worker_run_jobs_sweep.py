"""Worker-side run-end sweep (t_055dd556, incident step 3).

The dispatcher sweep is the safety net; the worker's own teardown is the fast
path. Whether the turn ended clean, blocked, or crashed, the attempt's finally
block reaps this run's own jobs *before* booking ``worker_result`` — pipes and
systemd scopes free deterministically, without waiting for the next dispatch
tick. The sweep must never raise: it runs in a finally whose caller may be
mid-exception, and the booking of the result outranks any cleanup.
"""
import contextlib
import json

import pytest

import gateway.session_kanban as sk
from hermes_cli.kanban_db_dispatch import run_jobs

CTX = {"task_id": "t_x", "run_id": 5, "db": "/nonexistent/board.db",
       "claim_lock": "lock", "board": "default"}


@pytest.fixture()
def order(monkeypatch):
    calls = []
    monkeypatch.setattr(run_jobs, "reap_local_run_jobs",
        lambda ctx, **kw: (calls.append(("reap", dict(ctx))), 0)[1])
    monkeypatch.setattr(sk, "_record_worker_result",
        lambda ctx, code, out: calls.append(("book", ctx, code, out)))
    monkeypatch.setattr(sk, "_run_task_turns",
        lambda agent, frame, history, context: {"final_response": "ok", "success": True})
    return calls


def _frame(context=CTX):
    return {"policy": {"kanban_json": json.dumps(context)}, "text": "work"}


class TestWorkerFinally:
    def test_clean_run_sweeps_before_booking(self, order):
        sk._run_worker_turns(object(), _frame(), [])
        assert order[0][0] == "reap" and order[0][1]["task_id"] == "t_x"
        assert order[0][1]["run_id"] == 5
        assert [c[0] for c in order] == ["reap", "book"]

    def test_crashed_run_still_sweeps(self, order, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("turn died")
        monkeypatch.setattr(sk, "_run_task_turns", boom)
        with pytest.raises(RuntimeError):
            sk._run_worker_turns(object(), _frame(), [])
        assert [c[0] for c in order] == ["reap", "book"]

    def test_non_kanban_turn_is_never_swept(self, order, monkeypatch):
        class Agent:
            def run_conversation(self, *a, **k):
                return {"final_response": "x"}

        @contextlib.contextmanager
        def workspace(_frame):
            yield None
        monkeypatch.setattr(sk, "_worker_workspace", workspace)
        sk._run_worker_turns(Agent(), {"policy": {}, "text": "hi"}, [])
        assert [c[0] for c in order] == []


class TestSweepHardening:
    def test_sweep_never_raises_on_junk(self):
        assert run_jobs.reap_local_run_jobs({}) == 0
        assert run_jobs.reap_local_run_jobs({"task_id": "t", "run_id": "junk"}) == 0
        assert run_jobs.reap_local_run_jobs(None) == 0

    def test_sweep_targets_only_its_own_stamp(self, tmp_path, monkeypatch):
        # The fast path knows its stamp, so it needs no board DB: exactly the
        # records with this task+run pair are killed, nothing else.
        home = tmp_path / "home"
        home.mkdir()
        entry = {"session_id": "proc_a", "pid": 4242, "host_start_time": 1,
                 "systemd_unit": None, "started_at": 0,
                 "kanban_task_id": "t_x", "kanban_run_id": 5, "kanban_board": "default"}
        stranger = dict(entry, session_id="proc_b", pid=99,
                        kanban_task_id="t_other", kanban_run_id=1)
        (home / "processes.json").write_text(json.dumps([entry, stranger]), encoding="utf-8")
        from hermes_constants import get_hermes_home
        monkeypatch.setattr("hermes_constants.get_hermes_home", lambda: home)
        killed = []
        n = run_jobs.reap_local_run_jobs(CTX, kill_fn=killed.append)
        assert n == 1 and killed and killed[0]["session_id"] == "proc_a"
