"""The update-resume replay must not depend on luck (t_8aa55c23, update 2026-12-03).

The replay of a paused bare gateway died three ways in one update: the captured
``python -m hermes_cli.main ...`` form only resolves through the original launcher's
cwd/PYTHONPATH, so a replay under a scrubbed env raised ModuleNotFoundError x3; the
30s readiness window guaranteed a timeout for a standalone home whose boot measured
~3.5 min; and a replay aimed at a home the stopped gateway had not released yet
aborted with exit 1 beside it. Each fix gets its own test below.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


# ── defect 1: the replay must carry the launcher's start-up contract ─────────────

def test_a_captured_module_form_replay_is_rebuilt_through_the_launch_contract():
    """`python -m hermes_cli.main` survives capture but not replay: the module is on
    sys.path only because the original launcher's cwd or PYTHONPATH carried the
    checkout. The rebuild drops the interpreter for the -I -c bootstrap that injects
    the checkout itself, and keeps every Hermes argument in order."""
    from hermes_cli._launchers import normalized_gateway_replay_argv
    root = Path("/opt/hermes-checkout")
    out = normalized_gateway_replay_argv(root, [
        "/store/bin/python3", "-m", "hermes_cli.main", "gateway", "run", "--quiet", "--idle-exit"])
    assert out[1:3] == ["-I", "-c"], out
    assert repr(str(root)) in out[3], "the bootstrap must inject THIS checkout's sys.path"
    assert out[4:] == ["gateway", "run", "--quiet", "--idle-exit"], out
    assert normalized_gateway_replay_argv(root, out) == out, "normalizing twice must be a no-op"


def test_a_captured_script_path_form_replay_is_rebuilt_too():
    """`python -I -B <checkout>/hermes_cli/main.py gateway run` is another launcher
    form with the same cwd-independent contract; a relative-profile invocation keeps
    its --profile selector through the rebuild."""
    from hermes_cli._launchers import normalized_gateway_replay_argv
    root = Path("/opt/hermes-checkout")
    out = normalized_gateway_replay_argv(root, [
        "/store/bin/python3", "-I", "-B", str(root / "hermes_cli" / "main.py"),
        "gateway", "run", "--quiet"])
    assert out[1:3] == ["-I", "-c"], out
    assert out[4:] == ["gateway", "run", "--quiet"], out
    win = normalized_gateway_replay_argv(root, [
        r"C:\hermes\hermes_cli\main.py", "gateway", "run", "--replace"])
    assert win[4:] == ["gateway", "run", "--replace"], win


@pytest.mark.parametrize("argv", [
    ["hermes", "gateway", "run"],
    ["/bin/sh", "-c", "python -m hermes_cli.main gateway run"],
    ["/usr/bin/python3", "-m", "uvicorn", "app:app"],
], ids=["shim", "shell-wrapped", "foreign-module"])
def test_a_command_line_without_a_recognizable_entry_replays_unchanged(argv):
    """The rebuild is a repair, never a guess: whatever cannot be pinned to this
    checkout's entry point is replayed exactly as recorded."""
    from hermes_cli._launchers import normalized_gateway_replay_argv
    assert normalized_gateway_replay_argv(Path("/opt/hermes-checkout"), argv) == argv


def test_capture_records_the_command_line_verbatim(monkeypatch, tmp_path):
    """Capture is a recorder, not a repair: it returns the live command line exactly
    as the process carries it. The rebuild runs at the replay's spawn point, so even
    tokens recorded before the fix are repaired when they are replayed (see the
    defect-3 tests, which pin the launch contract on the recorded spawn)."""
    from hermes_cli import gateway as gw

    recorded = ["/store/bin/python3", "-m", "hermes_cli.main", "gateway", "run", "--quiet"]

    class _FakeProcess:
        def __init__(self, pid):
            self.pid = pid

        def cmdline(self):
            return list(recorded)

    class _FakePsutil:
        Process = _FakeProcess

    monkeypatch.setitem(sys.modules, "psutil", _FakePsutil)
    # A worktree checkout under the real ~/.hermes is guarded from IO in tests.
    monkeypatch.setattr(gw, "PROJECT_ROOT", tmp_path / "checkout")
    assert gw._capture_gateway_argv(4242) == recorded


# ── defect 2: the readiness window must cover a real boot ────────────────────────

def test_the_readiness_window_covers_a_multi_minute_standalone_boot():
    """A standalone profile running MCP servers took ~3.5 min from exec to first
    beat; the old 30s window made 'did not come up within 30s' near-guaranteed for
    those homes. A child that dies fast still fails fast (the loop polls proc.poll)."""
    from hermes_cli import update_cmd_posix_pause as m
    assert m._READY_TIMEOUT_S >= 240, m._READY_TIMEOUT_S


# ── defect 3: a home the stopped gateway never released must be taken, not aborted ─

@pytest.fixture()
def _replay_env(tmp_path, monkeypatch):
    """_relaunch_bare with its edges stubbed: a fake Popen records the spawn, and
    _gateway_on_home replays a scripted identity sequence. Returns the module, the
    recorded spawns, and a setter for the identity sequence."""
    from hermes_cli import update_cmd_posix_pause as m
    import hermes_cli.gateway as gw

    spawned: list[list[str]] = []

    class _FakeProc:
        def poll(self):
            return None

    class _FakeSubprocess:
        DEVNULL, STDOUT = subprocess.DEVNULL, subprocess.STDOUT

        def Popen(self, argv, **kwargs):
            spawned.append(list(argv))
            return _FakeProc()

    identity: list[int | None] = []
    monkeypatch.setattr(m, "subprocess", _FakeSubprocess())
    monkeypatch.setattr(m, "_gateway_on_home", lambda home, exclude: identity.pop(0))
    monkeypatch.setattr(m, "_bare_replay_env", lambda home: {})
    monkeypatch.setattr(m, "_READY_TIMEOUT_S", 3.0)
    # A worktree checkout under the real ~/.hermes is guarded from IO in tests; the
    # rebuild only needs SOME stable root to embed, CI's checkout resolves on its own.
    monkeypatch.setattr(gw, "PROJECT_ROOT", tmp_path / "checkout")
    return m, spawned, identity


@pytest.mark.platforms("posix")
def test_a_replay_replaces_a_stopped_gateway_that_never_released_the_home(tmp_path, monkeypatch,
                                                                          _replay_env):
    """The incident: the pause stopped the gateway, the resume finds the home still
    served by that exact PID, and the old code spawned a twin that exited 1 beside it
    ('A gateway is already running'). The replay must wait out the stop budget and
    then take the home with --replace — the rebuild and the replace in one spawn."""
    from gateway.status import get_process_start_time
    m, spawned, identity = _replay_env
    stale = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             stdin=subprocess.DEVNULL)
    monkeypatch.setattr(m, "_STOP_TIMEOUT_S", 0.3)
    home = tmp_path / "home"
    home.mkdir()
    entry = {"pid": stale.pid, "ct": get_process_start_time(stale.pid), "kind": "bare-process",
             "argv": ["/store/bin/python3", "-m", "hermes_cli.main", "gateway", "run"],
             "home": str(home)}
    try:
        # pre-check: the stopped PID still serves the home → wait → still up → replace;
        # post-spawn: not yet up, then the replay's PID takes the home.
        identity += [stale.pid, None, 4242]
        assert m._relaunch_bare(entry) == 4242
    finally:
        stale.kill()
        stale.wait(timeout=10)
    assert len(spawned) == 1, spawned
    argv = spawned[0]
    assert argv[1:3] == ["-I", "-c"], f"the replay must carry the launch contract: {argv}"
    assert argv[4:] == ["gateway", "run", "--replace"], argv
    assert (home / "logs" / "gateway-update-resume.log").exists()


@pytest.mark.platforms("posix")
def test_a_replay_waits_out_a_draining_gateway_and_spawns_without_replace(tmp_path, _replay_env):
    """A stopped gateway released the home within the stop budget: normal replay,
    no --replace — the replace is reserved for a home that refuses to open."""
    from gateway.status import get_process_start_time
    m, spawned, identity = _replay_env
    stale = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.2)"],
                             stdin=subprocess.DEVNULL)
    ct = get_process_start_time(stale.pid)
    home = tmp_path / "home"
    home.mkdir()
    entry = {"pid": stale.pid, "ct": ct, "kind": "bare-process",
             "argv": [sys.executable, "-m", "hermes_cli.main", "gateway", "run"], "home": str(home)}
    identity += [stale.pid, None, 4242]
    stale.wait(timeout=10)  # the drain completes while the replay waits
    assert m._relaunch_bare(entry) == 4242
    assert spawned[0][4:] == ["gateway", "run"], spawned[0]
    assert "--replace" not in spawned[0], spawned[0]


@pytest.mark.platforms("posix")
def test_a_gateway_another_process_started_is_adopted_not_replaced(tmp_path, _replay_env):
    """Someone started the home's gateway between the stop and the resume: adopt it
    (the recorded behavior) instead of replacing or duplicating it."""
    m, spawned, identity = _replay_env
    home = tmp_path / "home"
    home.mkdir()
    entry = {"pid": 4242, "ct": None, "kind": "bare-process",
             "argv": [sys.executable, "-m", "hermes_cli.main", "gateway", "run"], "home": str(home)}
    identity += [9999]  # a live, verified gateway that is not the stopped one
    assert m._relaunch_bare(entry) == 9999
    assert spawned == [], "a healthy gateway someone started must not be replaced"
