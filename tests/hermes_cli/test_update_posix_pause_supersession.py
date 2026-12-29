"""Paused-gateway replay: host-gateway supersession and the install's launch contract.

Field defects: (1) after the multiplex migration, a per-profile gateway paused before the update
replayed forever — the host-ownership guard permanently refused it (exit 78), yet the resume kept
the entry armed and re-failed on every launch. (2) The replay re-spawned the gateway's recorded
argv verbatim, and legacy ``<interpreter> -m hermes_cli.main`` commands die at once under the
store-python launcher (``ModuleNotFoundError: No module named 'hermes_cli'``), looping forever.

The supersession judgment runs as a one-shot sibling interpreter (``pause._HOST_GUARD_PROBE``) —
never an in-process import, because resume operates after the code swap — so these tests fake the
probe at the ``subprocess.run`` seam: JSON in the probe's own wire format drives the verdicts.
"""

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import hermes_cli.update_cmd_posix_pause as pause

BARE_HOME = "/home/claude/.hermes/profiles/qa-rate429"


def _token(entry):
    return {
        "platform": "posix",
        "resume_needed": True,
        "posix_stopped": True,
        "posix_units": [],
        "unmapped": [entry],
        "unmapped_pids": [entry["pid"]],
        "profiles": {},
    }


def _entry(tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    return {
        "pid": 890033,
        "argv": ["/opt/custom/hermes-gw", "gateway", "run"],
        "home": str(home),
        "ct": 1796290106.0,
    }


def _probe_seq(monkeypatch, *verdicts):
    """Feed the probe seam. Each verdict is ``(superseded, message)``, or an Exception the probe
    child raises/dies with (the fail-open path). The last verdict sticks for later probes."""
    seen = []
    queue = list(verdicts)

    def fake_run(argv, **kw):
        # argv: [python, "-c", snippet, home, replace]
        seen.append((argv[3], argv[4]))
        verdict = queue.pop(0) if queue else verdicts[-1]
        if isinstance(verdict, Exception):
            raise verdict
        superseded, message = verdict
        answer = json.dumps({"superseded": superseded, "message": message})
        return SimpleNamespace(returncode=0, stdout=answer + "\n", stderr="")

    monkeypatch.setattr(pause.subprocess, "run", fake_run)
    return seen


def _no_gateway_on_home(monkeypatch):
    monkeypatch.setattr(pause, "_gateway_on_home", lambda home, exclude: None)
    monkeypatch.setattr(pause, "_bare_replay_env", lambda home: {})


class _Proc:
    """Fake Popen child: pops recorded exit codes from poll() (empty = still running)."""

    def __init__(self, exits=()):
        self._exits = list(exits)
        self.returncode = None

    def poll(self):
        if self._exits:
            self.returncode = self._exits.pop(0)
        return self.returncode


# ---------------------------------------------------------------- supersession


def test_permanent_host_refuse_is_discharged_as_superseded_and_never_retried(
    tmp_path, monkeypatch, capsys, caplog
):
    """Acceptance (2): the pre-multiplex profile gateway is served-or-refused permanently by the
    host gateway; resume marks it superseded, and a later resume has nothing left to retry."""
    entry = _entry(tmp_path)
    token = _token(entry)
    _no_gateway_on_home(monkeypatch)
    seen = _probe_seq(
        monkeypatch,
        (True, "A gateway already owns this host. PID 23671 serves every profile."),
    )
    monkeypatch.setattr(
        pause.subprocess,
        "Popen",
        lambda *a, **k: pytest.fail("must not spawn: the guard refuses forever"),
    )

    with caplog.at_level(logging.INFO, logger="hermes_cli.update_cmd_posix_pause"):
        pause.resume_paused_set(token)  # must NOT raise

    assert token["unmapped"] == [] and token["unmapped_pids"] == []
    assert token["resume_needed"] is False and token["posix_stopped"] is False
    out = capsys.readouterr().out
    assert "Superseded by the host gateway, not retried" in out
    assert "A gateway already owns this host" in caplog.text  # the guard's own words are logged

    # A second resume (next launch's recovery of the same record) never re-armed it: nothing left.
    pause.resume_paused_set(token)
    assert seen == [(entry["home"], "0")]  # judged exactly once, ever


def test_attach_verdict_is_superseded_too(tmp_path, monkeypatch):
    """An owner that already serves the profile: the replay would exit silently forever — same
    discharge; the host process owns the service either way."""
    token = _token(_entry(tmp_path))
    _no_gateway_on_home(monkeypatch)
    _probe_seq(monkeypatch, (True, "The host gateway already serves profile qa-rate429."))
    monkeypatch.setattr(
        pause.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn")
    )

    pause.resume_paused_set(token)
    assert token["unmapped"] == []


def test_transient_refuse_stays_retryable(tmp_path, monkeypatch):
    """'The owner has not published its served set yet' is a runtime observation, not a
    verdict: the replay must still be attempted and still be owed."""
    entry = _entry(tmp_path)
    token = _token(entry)
    _no_gateway_on_home(monkeypatch)
    _probe_seq(monkeypatch, (False, "The owner has not answered yet."))
    spawned = []
    monkeypatch.setattr(
        pause.subprocess,
        "Popen",
        lambda argv, **k: spawned.append(list(argv)) or _Proc(),
    )
    monkeypatch.setattr(pause, "_READY_TIMEOUT_S", 0.05)

    with pytest.raises(RuntimeError, match="Could not restart every paused gateway"):
        pause.resume_paused_set(token)

    assert len(spawned) == 1  # attempted...
    assert token["unmapped"] == [entry]  # ...and still owed


def test_replay_racing_into_a_permanent_refuse_is_superseded(tmp_path, monkeypatch):
    """The owner settled between the pre-spawn probe (no verdict) and the child's exit 78:
    re-judge once; a superseding verdict now is not a failure to keep retrying."""
    entry = _entry(tmp_path)
    token = _token(entry)
    _no_gateway_on_home(monkeypatch)
    _probe_seq(monkeypatch, (False, ""), (True, "A gateway already owns this host."))
    monkeypatch.setattr(pause.subprocess, "Popen", lambda argv, **k: _Proc(exits=[78]))

    pause.resume_paused_set(token)
    assert token["unmapped"] == [] and token["resume_needed"] is False


def test_non_guard_exit_is_still_a_failure(tmp_path, monkeypatch):
    """Over-supersession guard: a crash (exit 1) with no host verdict is an ordinary failure —
    the entry stays owed and the resume reports it."""
    entry = _entry(tmp_path)
    token = _token(entry)
    _no_gateway_on_home(monkeypatch)
    _probe_seq(monkeypatch, (False, ""), (False, ""))
    monkeypatch.setattr(pause.subprocess, "Popen", lambda argv, **k: _Proc(exits=[1]))

    with pytest.raises(RuntimeError, match="exited 1"):
        pause.resume_paused_set(token)
    assert token["unmapped"] == [entry]


def test_broken_host_probe_replays_as_before(tmp_path, monkeypatch):
    """A probe child that cannot answer (dies, times out, speaks garbage) must never block the
    replay: unknown host state means 'as before'."""
    entry = _entry(tmp_path)
    token = _token(entry)
    _no_gateway_on_home(monkeypatch)
    _probe_seq(monkeypatch, OSError("probe child cannot spawn"))
    spawned = []
    monkeypatch.setattr(
        pause.subprocess,
        "Popen",
        lambda argv, **k: spawned.append(list(argv)) or _Proc(),
    )
    monkeypatch.setattr(pause, "_READY_TIMEOUT_S", 0.05)

    with pytest.raises(RuntimeError, match="Could not restart"):
        pause.resume_paused_set(token)
    assert len(spawned) == 1


def test_probe_snippet_answers_against_the_real_host_attach(tmp_path, monkeypatch):
    """The JSON contract is not mock-shaped: run the real snippet in a real sibling interpreter
    from this install. A fresh home has no host record, so nothing is superseded and the replay
    proceeds — the same answer the gateway's own attach guard would act on."""
    entry = _entry(tmp_path)
    monkeypatch.setattr(pause, "_bare_replay_env", lambda home: {})
    assert pause._host_guard_verdict(entry) is None


# ---------------------------------------------------------------- launch contract


LEGACY_PY = "/home/claude/.hermes/tools/python-3.11.9-linux-x86_64/bin/python3"


def test_legacy_module_replay_reuses_the_supervisors_python(tmp_path, monkeypatch):
    """Acceptance (3): a recorded ``-m hermes_cli.main`` command is rebuilt through the same
    launch contract that boots every fresh gateway — resolved store python, isolated mode,
    bootstrap — with the recorded args and home preserved."""
    from hermes_cli._launchers import runtime_command

    entry = _entry(tmp_path)
    entry["argv"] = [LEGACY_PY, "-m", "hermes_cli.main", "gateway", "run"]
    monkeypatch.setattr(
        "hermes_cli._launchers.resolve_store_python",
        lambda root, **kw: Path("/store/bin/python3.11"),
    )

    cmd = pause._relaunch_command(entry)

    assert (
        cmd[0] == "/store/bin/python3.11"
    )  # NOT the bare tools interpreter that cannot import the package
    assert cmd[1] == "-I" and cmd[2] == "-c"
    assert "hermes_cli.main" in cmd[3] and "runpy" in cmd[3]
    assert (
        entry["home"] in cmd[3]
    )  # the recorded profile home is pinned into the command
    assert cmd[4:] == ["gateway", "run"]
    root = Path(pause.__file__).resolve().parents[1]
    assert cmd == runtime_command(root, ["gateway", "run"], home=entry["home"])


def test_custom_launcher_argv_passes_through(tmp_path, monkeypatch):
    """Anything that is not the recognized legacy module shape is the operator's own command."""
    entry = _entry(tmp_path)
    entry["argv"] = ["/opt/custom/hermes-gw", "gateway", "run"]
    assert pause._relaunch_command(entry) == entry["argv"]


def test_module_token_beyond_the_interpreter_args_passes_through(tmp_path):
    """A ``-m hermes_cli.main`` deeper than one flag behind argv[0] is the launcher's own
    argument, not the legacy shape — rewriting around it would corrupt a working command."""
    entry = _entry(tmp_path)
    entry["argv"] = ["/opt/wrap", "exec", "--", "-m", "hermes_cli.main", "gateway"]
    assert pause._relaunch_command(entry) == entry["argv"]


def test_bare_replay_spawns_the_resolved_command(tmp_path, monkeypatch):
    """End-to-end through the replay itself: the spawned command is the launch contract's, and
    the module-missing death loop is gone."""
    entry = _entry(tmp_path)
    entry["argv"] = [LEGACY_PY, "-m", "hermes_cli.main", "gateway", "run"]
    monkeypatch.setattr(
        "hermes_cli._launchers.resolve_store_python",
        lambda root, **kw: Path("/store/bin/python3.11"),
    )
    _probe_seq(monkeypatch, (False, ""))
    monkeypatch.setattr(pause, "_bare_replay_env", lambda home: {})
    adopted = iter([None, None, 999])
    monkeypatch.setattr(pause, "_gateway_on_home", lambda home, exclude: next(adopted))
    spawned = []
    monkeypatch.setattr(
        pause.subprocess,
        "Popen",
        lambda argv, **k: spawned.append(list(argv)) or _Proc(),
    )

    assert pause._relaunch_bare(entry) == 999
    assert spawned[0][0] == "/store/bin/python3.11"
    assert spawned[0][4:] == ["gateway", "run"]
    assert (Path(entry["home"]) / "logs" / "gateway-update-resume.log").exists()
