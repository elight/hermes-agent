"""Paused-gateway replay: host-gateway supersession and the install's launch contract.

Field defects: (1) after the multiplex migration, a per-profile gateway paused before the update
replayed forever — the host-ownership guard permanently refused it (exit 78), yet the resume kept
the entry armed and re-failed on every launch. (2) The replay re-spawned the gateway's recorded
argv verbatim, and legacy ``<interpreter> -m hermes_cli.main`` commands die at once under the
store-python launcher (``ModuleNotFoundError: No module named 'hermes_cli'``), looping forever.
"""

from pathlib import Path

import pytest

import hermes_cli.update_cmd_posix_pause as pause
from gateway.host_attach import ATTACH, REFUSE, START, HostAttachDecision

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


def _decide_seq(monkeypatch, *decisions):
    seen = []
    queue = list(decisions)

    def fake_decide(our_home, *, replace=False):
        seen.append((str(our_home), replace))
        return queue.pop(0) if queue else decisions[-1]

    monkeypatch.setattr("gateway.host_attach.decide", fake_decide)
    return seen


def _refuse(message="A gateway already owns this host.", **kw):
    return HostAttachDecision(REFUSE, message, transient=kw.get("transient", False))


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
    tmp_path, monkeypatch, capsys
):
    """Acceptance (2): the pre-multiplex profile gateway is served-or-refused permanently by the
    host gateway; resume marks it superseded, and a later resume has nothing left to retry."""
    entry = _entry(tmp_path)
    token = _token(entry)
    _no_gateway_on_home(monkeypatch)
    seen = _decide_seq(monkeypatch, _refuse())
    monkeypatch.setattr(
        pause.subprocess,
        "Popen",
        lambda *a, **k: pytest.fail("must not spawn: the guard refuses forever"),
    )

    pause.resume_paused_set(token)  # must NOT raise

    assert token["unmapped"] == [] and token["unmapped_pids"] == []
    assert token["resume_needed"] is False and token["posix_stopped"] is False
    assert "Superseded by the host gateway, not retried" in capsys.readouterr().out

    # A second resume (next launch's recovery of the same record) never re-armed it: nothing left.
    pause.resume_paused_set(token)
    assert seen == [(entry["home"], False)]  # judged exactly once, ever


def test_attach_verdict_is_superseded_too(tmp_path, monkeypatch):
    """An owner that already serves the profile: the replay would exit silently forever — same
    discharge; the host process owns the service either way."""
    token = _token(_entry(tmp_path))
    _no_gateway_on_home(monkeypatch)
    _decide_seq(
        monkeypatch,
        HostAttachDecision(
            ATTACH,
            "The host gateway already serves profile qa-rate429.",
            transient=True,
        ),
    )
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
    _decide_seq(monkeypatch, _refuse("The owner has not answered yet.", transient=True))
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
    """The owner settled between the pre-spawn probe (START) and the child's exit 78: re-judge
    once; a permanent verdict now is a supersession, not a failure to keep retrying."""
    entry = _entry(tmp_path)
    token = _token(entry)
    _no_gateway_on_home(monkeypatch)
    _decide_seq(monkeypatch, HostAttachDecision(START, ""), _refuse())
    monkeypatch.setattr(pause.subprocess, "Popen", lambda argv, **k: _Proc(exits=[78]))

    pause.resume_paused_set(token)
    assert token["unmapped"] == [] and token["resume_needed"] is False


def test_non_guard_exit_is_still_a_failure(tmp_path, monkeypatch):
    """Over-supersession guard: a crash (exit 1) with no host verdict is an ordinary failure —
    the entry stays owed and the resume reports it."""
    entry = _entry(tmp_path)
    token = _token(entry)
    _no_gateway_on_home(monkeypatch)
    _decide_seq(
        monkeypatch, HostAttachDecision(START, ""), HostAttachDecision(START, "")
    )
    monkeypatch.setattr(pause.subprocess, "Popen", lambda argv, **k: _Proc(exits=[1]))

    with pytest.raises(RuntimeError, match="exited 1"):
        pause.resume_paused_set(token)
    assert token["unmapped"] == [entry]


def test_broken_host_probe_replays_as_before(tmp_path, monkeypatch):
    """A decide() that raises must never block the replay: unknown host state means 'as before'."""
    entry = _entry(tmp_path)
    token = _token(entry)
    _no_gateway_on_home(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("host probe exploded")

    monkeypatch.setattr("gateway.host_attach.decide", boom)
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


def test_bare_replay_spawns_the_resolved_command(tmp_path, monkeypatch):
    """End-to-end through the replay itself: the spawned command is the launch contract's, and
    the module-missing death loop is gone."""
    entry = _entry(tmp_path)
    entry["argv"] = [LEGACY_PY, "-m", "hermes_cli.main", "gateway", "run"]
    monkeypatch.setattr(
        "hermes_cli._launchers.resolve_store_python",
        lambda root, **kw: Path("/store/bin/python3.11"),
    )
    monkeypatch.setattr(
        "gateway.host_attach.decide", lambda home, **kw: HostAttachDecision(START, "")
    )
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
