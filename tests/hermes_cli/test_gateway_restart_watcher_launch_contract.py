"""The detached restart watcher respawns the gateway ON the launch contract, not verbatim.

The respawn argv is the live gateway's captured command line. A hand-started bare gateway records
``python -m hermes_cli.main …``, which resolves only through the launcher's cwd or PYTHONPATH — the
detached watcher inherits neither, so a verbatim respawn dies at import (the 2026-12-03
update-resume replay, three times over; the fleet/Windows cmdline fallbacks share the watcher).
The watcher rebuilds the recorded command through ``normalized_gateway_replay_argv`` before Popen.
These tests run the generated watcher itself and pin exactly what it hands to ``subprocess.Popen``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli.gateway_restart_watcher import watcher_source

REPO = Path(__file__).resolve().parents[2]

# Darwin excluded too: there the respawn may be claimed by the launchd supervisor (start_gateway_job)
# instead of Popen, so the capture would observe nothing. The contract rebuild itself is platform-agnostic.
pytestmark = pytest.mark.skipif(sys.platform in ("win32", "darwin"),
                                reason="captures the watcher's POSIX respawn Popen in-process")

# Runs the watcher with subprocess.Popen recorded, then replays the argv into it the way
# gateway._spawn_gateway_restart_watcher does (argv[1]=pid, argv[2:]=recorded command).
_RUNNER = """
import json, os, subprocess, sys
capture = os.environ["HERMES_WATCHER_CAPTURE"]
class _CapturingPopen:
    def __init__(self, args, **kwargs):
        env = kwargs.get("env")
        with open(capture, "a", encoding="utf-8") as fh:
            json.dump({"argv": [str(a) for a in args], "cwd": kwargs.get("cwd"),
                       "start_new_session": bool(kwargs.get("start_new_session")),
                       "env_keys": sorted(env) if env is not None else None}, fh)
            fh.write("\\n")
subprocess.Popen = _CapturingPopen
sys.argv = ["<watcher>", os.environ["HERMES_WATCHER_PID"],
            *os.environ["HERMES_WATCHER_ARGV"].split("\\x1f")]
exec(compile(open(os.environ["HERMES_WATCHER_SOURCE"], encoding="utf-8").read(), "<watcher>", "exec"),
     {"__name__": "__main__"})
"""


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _contract(args: list[str]) -> list[str]:
    """``runtime_command(REPO, args)`` computed out-of-process: store resolution reads the PM
    manifest under the real HERMES_HOME, which the test process itself may not touch."""
    probe = subprocess.run(
        [sys.executable, "-c",
         "import json, os, sys; from pathlib import Path; sys.path.insert(0, os.environ['HERMES_EXPECT_ROOT']);"
         " from hermes_cli._launchers import runtime_command;"
         " print(json.dumps(runtime_command(Path(os.environ['HERMES_EXPECT_ROOT']),"
         " json.loads(os.environ['HERMES_EXPECT_ARGS']))))"],
        env={**os.environ, "HERMES_EXPECT_ROOT": str(REPO), "HERMES_EXPECT_ARGS": json.dumps(args)},
        capture_output=True, text=True, timeout=60, check=True)
    return json.loads(probe.stdout)


def _respawn(tmp_path: Path, recorded: list[str], *, respawn_cwd: str = "",
             respawn_env_overlay: dict[str, str] | None = None) -> dict:
    """Run the real generated watcher against a dead PID with Popen recorded; the one record."""
    home = tmp_path / "home"
    home.mkdir()
    dead = _dead_pid()
    source = tmp_path / "watcher.py"
    source.write_text(watcher_source(dead, respawn_cwd=respawn_cwd,
                                     respawn_env_overlay=respawn_env_overlay or {},
                                     timeout_s=120.0, project_root=str(REPO)), encoding="utf-8")
    runner = tmp_path / "runner.py"
    runner.write_text(_RUNNER, encoding="utf-8")
    capture = tmp_path / "respawn.jsonl"
    env = {**os.environ, "HERMES_HOME": str(home),
           "HERMES_WATCHER_CAPTURE": str(capture), "HERMES_WATCHER_PID": str(dead),
           "HERMES_WATCHER_ARGV": "\x1f".join(recorded), "HERMES_WATCHER_SOURCE": str(source)}
    # cwd=tmp_path: the checkout is NOT under the watcher's working directory, so a respawn that
    # still depends on cwd (or the recorded interpreter) cannot import hermes_cli from here.
    done = subprocess.run([sys.executable, str(runner)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=90, check=False)
    assert done.returncode == 0, f"watcher exited {done.returncode}: {done.stderr}"
    records = []
    if capture.exists():
        for line in capture.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            # pid_exists_stdlib probes the old PID through Popen too; only the respawn is the gateway.
            if record["argv"] and record["argv"][0] != "ps":
                records.append(record)
    assert len(records) == 1, f"expected exactly one respawn, got {len(records)}; stderr:\n{done.stderr}"
    return records[0]


def test_bare_recorded_command_rebuilds_onto_the_launch_contract(tmp_path):
    recorded = [sys.executable, "-m", "hermes_cli.main", "gateway", "run", "--replace", "--profile", "probe"]
    record = _respawn(tmp_path, recorded)

    # Exactly the launcher's contract for the recorded Hermes arguments, whatever cwd the update ran in.
    assert record["argv"] == _contract(["gateway", "run", "--replace", "--profile", "probe"])
    assert record["argv"][1:3] == ["-I", "-c"]
    assert str(REPO) in record["argv"][3]  # the bootstrap injects the checkout, not the cwd
    assert record["argv"][4:] == recorded[3:]  # every Hermes argument survives, in order, untouched
    assert record["start_new_session"] is True


def test_script_path_entry_point_rebuilds_too(tmp_path):
    # psutil's captured cmdline for a gateway started by path records the script, not -m.
    recorded = [sys.executable, str(REPO / "hermes_cli" / "main.py"), "gateway", "run"]
    record = _respawn(tmp_path, recorded)
    assert record["argv"] == _contract(["gateway", "run"])


def test_wrapper_without_hermes_entry_point_respawns_verbatim(tmp_path):
    # A custom supervisor wrapper carries its own interpreter contract; rebuilding would be guessing.
    recorded = ["/usr/local/bin/hermes-gateway-wrap", "--fd", "3", "--profile", "probe"]
    record = _respawn(tmp_path, recorded)
    assert record["argv"] == recorded


def test_command_already_on_the_contract_is_not_rebuilt_twice(tmp_path):
    # Post-fix gateways record the launch contract itself; the rebuild must be idempotent.
    recorded = _contract(["gateway", "run", "--replace"])
    record = _respawn(tmp_path, recorded)
    assert record["argv"] == recorded


def test_stable_cwd_and_env_overlay_still_wrap_the_rebuilt_command(tmp_path):
    # The Windows cmdline fallback rides cwd + VIRTUAL_ENV/PYTHONPATH/HERMES_HOME overlays; the
    # rebuild replaces only interpreter+entry tokens, so the overlay must survive on the new form.
    recorded = [sys.executable, "-m", "hermes_cli.main", "gateway", "run"]
    overlay = {"VIRTUAL_ENV": r"C:\venvs\hermes", "PYTHONPATH": r"C:\checkout", "HERMES_HOME": r"C:\home"}
    record = _respawn(tmp_path, recorded, respawn_cwd=r"C:\stable", respawn_env_overlay=overlay)
    assert record["argv"] == _contract(["gateway", "run"])
    assert record["cwd"] == r"C:\stable"
    assert record["env_keys"] is not None, "the env overlay never rode the spawn"
    for key in overlay:
        assert key in record["env_keys"]
