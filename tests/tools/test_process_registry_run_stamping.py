"""Kanban run ownership of background jobs (t_055dd556, incident step 3).

Four test sweeps ran unowned for four hours inside the gateway cgroup after the
run that spawned them crashed: ``persist_on_release`` jobs had no owner
lifetime. The rule this suite pins: a job spawned under a granted kanban
admission (env ``HERMES_KANBAN_TASK`` + ``HERMES_KANBAN_RUN_ID``) is owned by
the RUN, stamped at registration and persisted to the checkpoint. An unstamped
job is exactly the #41225 intentionally-detached class (the dev-server case)
and no run-end path may touch it.
"""
import shlex
import sys
import time

import pytest

from terminal_backends import process_registry as pr
from terminal_backends.process_registry import ProcessRegistry, ProcessSession
from tools.process_registry_run_jobs import (
    KANBAN_JOB_REAP_GRACE_SECONDS,
    kanban_job_max_age_seconds,
    stamp_run_ownership,
)


def _wait_until(fn, timeout=5.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return False


@pytest.fixture()
def registry(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # The suite may run inside a kanban worker itself; clear the admission env
    # so "no env" really means no admission.
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    reg = ProcessRegistry()
    yield reg
    for sess in list(reg._running.values()):
        try:
            reg.kill_process(sess.id, consume_output=False)
        except Exception:
            pass


def _session(kanban_task_id="", kanban_run_id=0, kanban_board=""):
    return ProcessSession(id="proc_test0000", command="sleep 1", task_id="t", pid=None,
                          kanban_task_id=kanban_task_id, kanban_run_id=kanban_run_id,
                          kanban_board=kanban_board)


def _sleeper_command():
    return f'{shlex.quote(sys.executable)} -c "import time; time.sleep(300)"'


class TestStamping:
    def test_admission_env_stamps_task_run_and_board(self, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abc")
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "42")
        monkeypatch.setenv("HERMES_KANBAN_BOARD", "hermes-agent")
        s = _session()
        stamp_run_ownership(s)
        assert (s.kanban_task_id, s.kanban_run_id, s.kanban_board) == (
            "t_abc", 42, "hermes-agent",
        )

    def test_no_admission_env_stays_detached(self):
        # #41225: the dev-server class carries no kanban admission — it must
        # remain unstamped so no run-end path can claim it.
        s = _session()
        stamp_run_ownership(s)
        assert (s.kanban_task_id, s.kanban_run_id, s.kanban_board) == ("", 0, "")

    def test_task_without_run_id_stays_detached(self, monkeypatch):
        # A partial identity proves nothing about a run; never guess a run id.
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abc")
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
        s = _session()
        stamp_run_ownership(s)
        assert s.kanban_run_id == 0 and s.kanban_task_id == ""

    def test_garbage_run_id_stays_detached(self, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abc")
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "not-a-number")
        s = _session()
        stamp_run_ownership(s)
        assert (s.kanban_task_id, s.kanban_run_id) == ("", 0)

    def test_stamp_is_idempotent_never_clobbers(self, monkeypatch):
        # A recovered record keeps the stamp of the run that spawned it, even
        # when a later run of the same task re-adopts the process.
        s = _session(kanban_task_id="t_old", kanban_run_id=7, kanban_board="b")
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_new")
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "99")
        stamp_run_ownership(s)
        assert (s.kanban_task_id, s.kanban_run_id, s.kanban_board) == ("t_old", 7, "b")

    def test_fields_are_persisted_checkpoint_fields(self):
        # A reaper in the dispatcher reads processes.json, so the stamp must
        # survive serialization.
        assert "kanban_task_id" in pr._CHECKPOINT_FIELDS
        assert "kanban_run_id" in pr._CHECKPOINT_FIELDS
        assert "kanban_board" in pr._CHECKPOINT_FIELDS
        assert pr._CHECKPOINT_DEFAULTS["kanban_run_id"] == 0
        assert pr._CHECKPOINT_DEFAULTS["kanban_task_id"] == ""


class TestMaxAge:
    def test_task_max_runtime_wins(self):
        assert kanban_job_max_age_seconds(7200) == 7200

    def test_default_is_lower_than_the_generic_24h(self):
        # The card asks for a lower default for task-owned jobs; #29177's
        # generic ceiling is 86400.
        default = kanban_job_max_age_seconds(None)
        assert default == 43200
        assert default < 86400

    def test_knob_honoured_and_floor_clamped(self, monkeypatch):
        import hermes_cli.config as cfg_mod

        monkeypatch.setattr(cfg_mod, "read_raw_config", lambda: {"terminal": {"kanban_job_max_age_seconds": 60}})
        assert kanban_job_max_age_seconds(None) == 3600
        monkeypatch.setattr(cfg_mod, "read_raw_config", lambda: {"terminal": {"kanban_job_max_age_seconds": 86400}})
        assert kanban_job_max_age_seconds(None) == 86400

    def test_grace_always_positive(self):
        assert KANBAN_JOB_REAP_GRACE_SECONDS >= 60


class TestKillRunJobs:
    def test_run_end_kills_own_run_jobs_and_spares_everything_else(self, registry, monkeypatch):
        mine_cmd = _sleeper_command()
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_mine")
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "9")
        monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")
        mine = registry.spawn_local(mine_cmd, cwd="/tmp")
        assert (mine.kanban_task_id, mine.kanban_run_id) == ("t_mine", 9)

        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_other")
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "10")
        other_run = registry.spawn_local(mine_cmd, cwd="/tmp")

        monkeypatch.delenv("HERMES_KANBAN_TASK")
        monkeypatch.delenv("HERMES_KANBAN_RUN_ID")
        detached = registry.spawn_local(mine_cmd, cwd="/tmp")  # the #41225 dev server
        assert detached.kanban_task_id == ""

        killed = registry.kill_run_jobs(task_id="t_mine", run_id=9)
        assert mine.id in killed
        assert _wait_until(lambda: registry.poll(mine.id)["status"] == "exited"), "own-run job survived"
        assert registry.poll(other_run.id)["status"] == "running"
        assert registry.poll(detached.id)["status"] == "running"

        # Idempotent: a second sweep has nothing left to claim.
        assert registry.kill_run_jobs(task_id="t_mine", run_id=9) == []
        registry.kill_process(other_run.id, consume_output=False)
        registry.kill_process(detached.id, consume_output=False)
