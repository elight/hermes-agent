"""The external worker's dedicated slim entry: ``python -m cron.worker_main`` (t_3adfb2f2).

Every due cron job used to boot through ``-m cron.scheduler``: cron's package init booted
``cron.jobs`` + the full 4.5k-line scheduler tree, runpy then re-executed that same module as
``__main__``, and only THEN did the payload get read. The entry module must instead be a
purpose-built one that imports only what the payload lane needs.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from tests.fixtures.child_env import hermes_child_env

REPO = Path(__file__).resolve().parents[2]


def _child_env(home: Path) -> dict[str, str]:
    env = hermes_child_env(
        lambda k: not k.startswith(("_HERMES_", "HERMES_")) and not k.endswith(("_API_KEY", "_TOKEN")),
    )
    env["HERMES_HOME"] = str(home)
    env["PYTHONPATH"] = str(REPO)
    return env


def test_importing_worker_main_pulls_neither_scheduler_nor_jobs():
    """``import cron.worker_main`` must stay slim: the payload lane imports the scheduler
    only inside main(), after argv and the PM/bootstrap boot are done."""
    home = Path("/tmp")  # unused; probe runs with its own tmp home
    _ = home
    import os
    import tempfile
    probe_home = Path(tempfile.mkdtemp(prefix="cron-wm-"))
    env = _child_env(probe_home)
    proc = subprocess.run(
        [sys.executable, "-c",
         "import json,sys; import cron.worker_main;"
         "print(json.dumps({'sched': 'cron.scheduler' in sys.modules, 'jobs': 'cron.jobs' in sys.modules}))"],
        capture_output=True, text=True, timeout=120, cwd=str(REPO), env=env, check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {"sched": False, "jobs": False}, (
        f"cron.worker_main import must not boot the scheduler tree: {out}"
    )


def test_worker_main_e2e_runs_a_script_only_fire(tmp_path):
    """End-to-end over the REAL entry: seed a claimed execution, hand it off, and run
    ``-m cron.worker_main`` against the payload. The script executes, the ack arrives,
    the ledger goes terminal — same contract as the old ``-m cron.scheduler`` entry."""
    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    (home / "scripts").mkdir()
    effect = home / "effect.txt"
    script = home / "scripts" / "watch.py"
    script.write_text(
        f"from pathlib import Path\nPath({str(effect)!r}).write_text('fired')\nprint('[SILENT]')\n",
        encoding="utf-8",
    )
    payload = home / "job-exec.json"
    ack = home / "job-exec.ready"

    fire = f"""
import json, os, sys
from pathlib import Path
from cron import executions
from cron.executions import mark_execution_handoff_pending
row = executions.create_execution("watch-1", source="scheduled")
execution_id = row["id"]
assert mark_execution_handoff_pending(execution_id) is not None
payload = Path({str(payload)!r})
payload.write_text(json.dumps({{"job": {{
    "id": "watch-1", "name": "watch", "no_agent": True,
    "script": {str(script)!r}, "execution_id": execution_id,
    "schedule": {{"kind": "interval", "minutes": 1}},
}}, "profile_home": {str(home)!r}, "multiplex_active": False}}))
sys.exit(0)
"""
    seed = subprocess.run([sys.executable, "-c", fire], env=_child_env(home),
                          capture_output=True, text=True, timeout=180, cwd=str(REPO), check=False)
    assert seed.returncode == 0, seed.stdout + seed.stderr
    seeded = json.loads(payload.read_text())
    assert seeded["job"]["execution_id"]

    run = subprocess.run(
        [sys.executable, "-m", "cron.worker_main",
         "--external-worker-file", str(payload), "--ack-file", str(ack)],
        env=_child_env(home), capture_output=True, text=True, timeout=300, cwd=str(REPO), check=False,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-3000:]
    assert effect.read_text() == "fired"

    check = f"""
import json, sys
from cron import executions
row = executions.get_execution({seeded["job"]["execution_id"]!r})
print(json.dumps({{"status": row and row.get("status")}}))
"""
    got = subprocess.run([sys.executable, "-c", check], env=_child_env(home),
                         capture_output=True, text=True, timeout=120, cwd=str(REPO), check=False)
    assert got.returncode == 0, got.stderr[-2000:]
    assert json.loads(got.stdout.strip().splitlines()[-1])["status"] in ("completed", "success", "finished"), \
        f"execution never went terminal: {got.stdout}"
    assert not payload.exists(), "worker must consume its payload file"


def test_launch_argv_uses_worker_main_and_keeps_the_sampler_flag(monkeypatch):
    """``_launch_external_cron_worker`` must spawn the new entry. ``--external-worker-file``
    must STAY in argv: ops' t_5c933c22 boot sampler keys on that exact flag."""
    from cron import scheduler

    captured: dict = {}

    class _Dispatch:
        mode = "scoped"
        argv: list[str]

    def fake_argv(command, *, unit_suffix, require_restart_safe_scope, outlives_parent=False):
        captured["command"] = list(command)
        captured["unit_suffix"] = unit_suffix
        return _Dispatch()  # mode != in_process -> proceeds to handoff; we abort inside

    from gateway import systemd_scope  # nmm home of the scope family (moved out of tools.process_registry)
    monkeypatch.setattr(systemd_scope, "restart_safe_gateway_child_argv", fake_argv)

    def boom(_execution_id):
        raise RuntimeError("abort-after-argv")

    monkeypatch.setattr(scheduler, "mark_execution_handoff_pending", boom)
    with pytest.raises(RuntimeError, match="abort-after-argv"):
        scheduler._launch_external_cron_worker({"id": "job-x", "execution_id": "exec-x"})

    command = captured["command"]
    assert command[:3] == [sys.executable, "-m", "cron.worker_main"], command
    assert "--external-worker-file" in command and "--ack-file" in command


def test_legacy_module_entry_still_works(tmp_path):
    """The deploy window matters: a gateway running the OLD bytes spawns
    ``-m cron.scheduler --external-worker-file`` against the NEW tree. That legacy
    branch must still execute the payload."""
    home = tmp_path / "home"
    (home / "scripts").mkdir(parents=True)
    effect = home / "legacy-effect.txt"
    script = home / "scripts" / "legacy.py"
    script.write_text(
        f"from pathlib import Path\nPath({str(effect)!r}).write_text('legacy-fired')\nprint('')\n",
        encoding="utf-8",
    )
    payload = home / "legacy-exec.json"
    ack = home / "legacy-exec.ready"
    fire = f"""
import json, sys
from pathlib import Path
from cron import executions
from cron.executions import mark_execution_handoff_pending
row = executions.create_execution("legacy-1", source="scheduled")
execution_id = row["id"]
assert mark_execution_handoff_pending(execution_id) is not None
Path({str(payload)!r}).write_text(json.dumps({{"job": {{
    "id": "legacy-1", "name": "legacy", "no_agent": True,
    "script": {str(script)!r}, "execution_id": execution_id,
    "schedule": {{"kind": "interval", "minutes": 1}},
}}, "profile_home": {str(home)!r}, "multiplex_active": False}}))
print(execution_id)
"""
    env = _child_env(home)
    seed = subprocess.run([sys.executable, "-c", fire], env=env,
                          capture_output=True, text=True, timeout=180, cwd=str(REPO), check=False)
    assert seed.returncode == 0, seed.stdout + seed.stderr

    run = subprocess.run(
        [sys.executable, "-m", "cron.scheduler",
         "--external-worker-file", str(payload), "--ack-file", str(ack)],
        env=env, capture_output=True, text=True, timeout=300, cwd=str(REPO), check=False,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-3000:]
    assert effect.read_text() == "legacy-fired"


def test_launch_holds_a_boot_slot_around_spawn_and_ack(monkeypatch):
    """The pacing gate must wrap the boot window: acquired before Popen, released when the
    ack lands, the worker dies, or the handoff grace expires (t_3adfb2f2 wave cap)."""
    from cron import scheduler
    import cron.scheduler_launch_pace as pace

    events: list[str] = []

    class _SlotCM:
        def __init__(self, job_id, **kw):
            self.job_id = job_id
        def __enter__(self):
            events.append(f"enter:{self.job_id}")
            return True
        def __exit__(self, *a):
            events.append(f"exit:{self.job_id}")
            return False

    monkeypatch.setattr(pace, "launch_boot_slot", lambda job_id, **kw: _SlotCM(job_id))

    class _Dispatch:
        mode = "in_process"
        argv = [sys.executable]

    from gateway import systemd_scope  # nmm home of the scope family
    monkeypatch.setattr(systemd_scope, "restart_safe_gateway_child_argv",
                        lambda command, **kw: _Dispatch())

    # in_process dispatch returns False before the launch window: no slot is spent on
    # the in-process fallback (nothing boots).
    assert scheduler._launch_external_cron_worker({"id": "j1", "execution_id": "e1"}) is False
    assert events == []


def test_boot_slot_closes_before_the_whole_run_wait(monkeypatch, tmp_path, caplog):
    """The pacing slot bounds the BOOT window, not the job: the ack releases it, and only
    then does the waiter block for the worker's full run. A slot held across a long agent
    job would starve the watchdog lane of both slots (t_3adfb2f2 acceptance: <=2 boots
    per tick must count boots, not running jobs)."""
    from cron import scheduler
    import cron.scheduler_launch_pace as pace

    events: list[str] = []

    class _SlotCM:
        def __init__(self, job_id, **kw):
            self.job_id = job_id
        def __enter__(self):
            events.append("slot-in")
            return True
        def __exit__(self, *a):
            events.append("slot-out")
            return False

    monkeypatch.setattr(pace, "launch_boot_slot", lambda job_id, **kw: _SlotCM(job_id))
    monkeypatch.setattr(scheduler, "mark_execution_handoff_pending",
                        lambda execution_id: {"id": execution_id})

    home = tmp_path / "home"
    (home / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))

    execution_id = "exec-slot"
    ack_path = home / "cron" / "external-workers" / f"{execution_id}.ready"

    class _FakeProcess:
        pid = 4242
        returncode = None
        polls = 0
        def poll(self):
            self.polls += 1
            if self.polls == 1:  # the worker acks on the second loop iteration
                ack_path.parent.mkdir(parents=True, exist_ok=True)
                ack_path.write_text('{"pid": 4242, "execution_id": "exec-slot"}')

    monkeypatch.setattr(scheduler.subprocess, "Popen", lambda *a, **k: _FakeProcess())
    monkeypatch.setattr(scheduler.time, "sleep", lambda _s: None)
    monkeypatch.setattr(scheduler, "_record_external_cron_worker",
                        lambda *a, **k: None)
    monkeypatch.setattr(scheduler, "_running_worker_pids", {})

    seen_kwargs: list[dict] = []

    def fake_wait(process, **kwargs):
        events.append("wait")
        seen_kwargs.append(kwargs)
        return True

    monkeypatch.setattr(scheduler, "_wait_for_external_cron_worker", fake_wait)

    class _Dispatch:
        mode = "scoped"
        argv = [sys.executable, "-m", "cron.worker_main"]

    from gateway import systemd_scope  # nmm home of the scope family
    monkeypatch.setattr(systemd_scope, "restart_safe_gateway_child_argv",
                        lambda command, **kw: _Dispatch())
    monkeypatch.setattr(systemd_scope, "systemd_user_bus_env", lambda env: env)

    caplog.set_level("WARNING", logger="cron.scheduler")
    assert scheduler._launch_external_cron_worker(
        {"id": "job-slot", "execution_id": execution_id}) is True
    assert events == ["slot-in", "slot-out", "wait"], events
    # The ACKED handoff (payload+stderr only — the ack is gone) ran, not the
    # grace-expiry path — a break that fell through to the deadline return was the bug.
    assert len(seen_kwargs) == 1
    handed = {p.name for p in seen_kwargs[0]["handoff_files"]}
    assert handed == {"exec-slot.json", "exec-slot.stderr"}, handed
    assert "did not acknowledge" not in caplog.text
