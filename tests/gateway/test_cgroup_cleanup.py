"""Tests for the systemd ExecStopPost cgroup reaper (issue #37454, incident t_5c732c6d).

Beyond the original contract (never signal a live gateway), the incident added the
ordering doctrine: the kill sweep must be stdlib-only and run BEFORE anything can
stall. A test that cannot prove "no project import happened on the kill path"
would not pin the defect at all — so the bomb tests assert the adjudicator is
never even entered, and the adjudicator's budget expiry must hold, never kill.
"""

from __future__ import annotations

import os
import sys
import threading
import types
from pathlib import Path

import pytest

from gateway import cgroup_cleanup

GATEWAY_CMDLINE = "/opt/hermes/venv/bin/python -m hermes_cli.main gateway run"
PROFILE_CMDLINE = "/opt/hermes/venv/bin/python -m hermes_cli.main gateway --profile ops restart"
BOMB_CMDLINE = "python3 -c x=bytearray(2**31)"
PYTEST_CMDLINE = "/opt/hermes/venv/bin/python -m pytest tests/gateway/test_run_watchdog.py -x"
ORPHAN_CMDLINE = "bash -c adb forward tcp:8888 tcp:8889"


def _install_fake_matcher(monkeypatch, verdicts: dict[str, str | None]) -> list[str]:
    """Fake gateway.status_inline_source: phase 2's canonical entry point, no real chain."""
    module = types.ModuleType("gateway.status_inline_source")
    seen: list[str] = []

    def _gateway_command_subcommand(command: str) -> str | None:
        seen.append(command)
        return verdicts.get(command)

    module._gateway_command_subcommand = _gateway_command_subcommand
    monkeypatch.setitem(sys.modules, "gateway.status_inline_source", module)
    return seen


def _wire_cgroup(monkeypatch, cmdlines: dict[int, str | None]) -> list[tuple[int, int]]:
    """Fake procs file + /proc cmdlines; record every os.kill as (pid, signal)."""
    me = os.getpid()
    monkeypatch.setattr(cgroup_cleanup, "_read_cgroup_pids", lambda _p: [*cmdlines, me])
    monkeypatch.setattr(cgroup_cleanup, "_read_cmdline", lambda pid: cmdlines.get(pid))
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(cgroup_cleanup.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    return killed


class TestOwnCgroupPath:
    def test_parses_v2_cgroup_path(self, tmp_path, monkeypatch):
        proc_self = tmp_path / "cgroup"
        proc_self.write_text("0::/user.slice/user-1000.slice/hermes-gateway.service\n")
        monkeypatch.setattr(
            cgroup_cleanup,
            "Path",
            lambda p: proc_self if p == "/proc/self/cgroup" else Path(p),
        )

        assert cgroup_cleanup._own_cgroup_path() == "/user.slice/user-1000.slice/hermes-gateway.service"


class TestCheapKillFirst:
    """The incident doctrine: SIGKILLs happen from the stdlib, before any import."""

    def test_noop_when_procs_file_missing(self, tmp_path, monkeypatch):
        cgroup_path = "/missing.slice/hermes-gateway.service"
        monkeypatch.setattr(
            cgroup_cleanup,
            "Path",
            lambda p: tmp_path / "does-not-exist" if "cgroup.procs" in p else Path(p),
        )

        def _explode(*_a, **_kw):
            pytest.fail("os.kill must not be called when cgroup.procs is unreadable")

        monkeypatch.setattr(cgroup_cleanup.os, "kill", _explode)
        assert cgroup_cleanup.reap_cgroup(cgroup_path) == (0, False)

    def test_bombs_are_killed_without_entering_adjudication(self, monkeypatch):
        # The Dec 6 receipts: a memory bomb and an adb orphan sat in the cgroup
        # while the old guard burned the stop budget importing gateway.status.
        # Neither shape may reach the project import at all — not even the
        # light one — so the adjudicator is pinned as never-called.
        monkeypatch.setattr(
            cgroup_cleanup, "_adjudicate_held",
            lambda *_a, **_k: pytest.fail("phase 2 must not run when nothing is held"),
        )
        killed = _wire_cgroup(monkeypatch, {777: ORPHAN_CMDLINE, 888: BOMB_CMDLINE})

        assert cgroup_cleanup.reap_cgroup("/x.slice/g.service") == (2, False)
        assert killed == [(777, cgroup_cleanup.signal.SIGKILL), (888, cgroup_cleanup.signal.SIGKILL)]

    @pytest.mark.parametrize("cmdline, suspect", [
        (GATEWAY_CMDLINE, True),
        (PROFILE_CMDLINE, True),  # `--profile` sits between `gateway` and the verb
        ("/usr/bin/python -m gateway.run", True),
        ("/opt/hermes/bin/hermes-gateway", True),
        ("C:\\hermes\\hermes-gateway.exe run", True),
        ("/usr/bin/osascript -e tell application Finder to launch", True),  # JXA wrapper
        (ORPHAN_CMDLINE, False),
        (BOMB_CMDLINE, False),
        (PYTEST_CMDLINE, False),  # `tests/gateway/` is a path component, never a bare token
        ("/usr/bin/python -m pytest gateway/test_cache.py", False),
        ("node dist/tui-gateway.js", False),  # tui-gateway is not the gateway runtime
        # Bare-`gateway` shapes the canonical matcher reads as live runtime ("bare
        # `gateway` runs"): a false KILL here SIGKILLs a legacy unit's gateway.
        ("hermes gateway", True),
        ("hermes -p ops gateway", True),  # -p selector before the verb
        ("hermes gateway --profile ops", True),  # --profile selector after the verb
        ("hermes gateway --replace", True),  # flags-only tail
        ("/usr/bin/python3 -m hermes_cli.main gateway", True),  # module spelling, no `run`
        ("docker compose up gateway", False),  # bare `gateway` with NO Hermes entrypoint
    ])
    def test_suspect_predicate_over_holds_runtimes_only(self, cmdline, suspect):
        assert cgroup_cleanup._maybe_gateway_runtime(cmdline) is suspect

    def test_unreadable_cmdline_is_killed(self, monkeypatch):
        # Already-exited/zombie PIDs: exactly what the reaper clears (old contract).
        killed = _wire_cgroup(monkeypatch, {777: None})
        assert cgroup_cleanup.reap_cgroup("/x.slice/g.service") == (1, False)
        assert killed == [(777, cgroup_cleanup.signal.SIGKILL)]

    def test_dead_pid_between_read_and_signal_is_swallowed(self, monkeypatch):
        monkeypatch.setattr(cgroup_cleanup, "_read_cgroup_pids", lambda _p: [777])
        monkeypatch.setattr(cgroup_cleanup, "_read_cmdline", lambda _pid: BOMB_CMDLINE)

        def _gone(_pid, _sig):
            raise ProcessLookupError

        monkeypatch.setattr(cgroup_cleanup.os, "kill", _gone)
        assert cgroup_cleanup.reap_cgroup("/x.slice/g.service") == (0, False)


class TestLiveGatewayGuard:
    @pytest.mark.parametrize("cmdline, verb", [(GATEWAY_CMDLINE, "run"), (PROFILE_CMDLINE, "restart")])
    def test_reap_holds_live_gateway_and_main_reports(self, monkeypatch, cmdline, verb):
        # Regression (#37454): a live gateway PID still in cgroup.procs must
        # never be signalled — even under a systemd parent — and main() must
        # report the refusal with a non-zero exit.
        _install_fake_matcher(monkeypatch, {cmdline: verb})
        killed = _wire_cgroup(monkeypatch, {777: cmdline})

        assert cgroup_cleanup.reap_cgroup("/some.slice/some-gateway.service") == (0, True)
        assert killed == []
        monkeypatch.setattr(cgroup_cleanup, "_parent_is_systemd", lambda: True)
        monkeypatch.setattr(cgroup_cleanup, "_own_cgroup_path", lambda: "/some.slice/some-gateway.service")
        assert cgroup_cleanup.main() == 1

    def test_live_gateway_does_not_shield_other_leftovers(self, monkeypatch):
        # Incident amendment: the gateway protects itself, not the memory bombs.
        # Under pressure the other leftovers are what must die (KillMode=mixed
        # would SIGKILL them at TimeoutStopSec anyway).
        _install_fake_matcher(monkeypatch, {GATEWAY_CMDLINE: "run"})
        killed = _wire_cgroup(monkeypatch, {777: GATEWAY_CMDLINE, 888: BOMB_CMDLINE})

        assert cgroup_cleanup.reap_cgroup("/x.slice/g.service") == (1, True)
        assert killed == [(888, cgroup_cleanup.signal.SIGKILL)]

    def test_held_non_gateway_is_killed_after_adjudication(self, monkeypatch):
        # The guard must not destroy the feature it secures: an osascript the
        # canonical matcher proves is no gateway gets reaped in phase 2.
        held = "/usr/bin/osascript -e tell application Finder to launch"
        seen = _install_fake_matcher(monkeypatch, {held: None})
        killed = _wire_cgroup(monkeypatch, {777: held})

        assert cgroup_cleanup.reap_cgroup("/x.slice/g.service") == (1, False)
        assert killed == [(777, cgroup_cleanup.signal.SIGKILL)]
        assert seen == [held]


class TestAdjudicationBudget:
    def test_stalled_import_holds_instead_of_killing(self, monkeypatch, capsys):
        # The incident inside phase 2: importing the matcher inside a reclaimed
        # cgroup can block forever. The budget must expire toward HOLD (safe:
        # only runtime-shaped command lines were ever held), never toward kill.
        stalled = types.ModuleType("gateway.status_inline_source")
        block = threading.Event()

        def _stalled_attr(_name):
            block.wait()
            raise AttributeError(_name)

        stalled.__getattr__ = _stalled_attr
        monkeypatch.setitem(sys.modules, "gateway.status_inline_source", stalled)
        killed = _wire_cgroup(monkeypatch, {777: GATEWAY_CMDLINE})

        assert cgroup_cleanup.reap_cgroup("/x.slice/g.service", adjudication_budget_s=0.2) == (0, True)
        assert killed == []
        assert "adjudication unavailable" in capsys.readouterr().err
        block.set()  # release the daemon thread before the test process dies

    def test_failed_import_holds(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "gateway.status_inline_source", None)  # import raises
        killed = _wire_cgroup(monkeypatch, {777: GATEWAY_CMDLINE})

        assert cgroup_cleanup.reap_cgroup("/x.slice/g.service", adjudication_budget_s=1.0) == (0, True)
        assert killed == []

    @pytest.mark.parametrize("raw, expected", [(None, 20.0), ("", 20.0), ("5", 5.0), ("junk", 20.0), ("0", 20.0)])
    def test_budget_env_override(self, monkeypatch, raw, expected):
        if raw is None:
            monkeypatch.delenv("HERMES_CGROUP_CLEANUP_BUDGET_S", raising=False)
        else:
            monkeypatch.setenv("HERMES_CGROUP_CLEANUP_BUDGET_S", raw)
        assert cgroup_cleanup._adjudication_budget_s() == expected


class TestMain:
    def test_main_refuses_when_pid1_parent_is_not_systemd(self, tmp_path, monkeypatch):
        # Regression: a container where the gateway itself is PID 1 (or init
        # is tini/launchd) must NOT be authorized by "ppid == 1". PID 1 has to
        # present as systemd in /proc/1/comm like any other parent.
        comm = tmp_path / "comm"
        comm.write_text("tini\n")
        monkeypatch.setattr(cgroup_cleanup.os, "getppid", lambda: 1)
        monkeypatch.setattr(
            cgroup_cleanup,
            "Path",
            lambda p: comm if p == "/proc/1/comm" else Path(p),
        )

        def _explode(*_a, **_kw):
            pytest.fail("os.kill must not be called for a non-systemd PID 1 parent")

        monkeypatch.setattr(cgroup_cleanup.os, "kill", _explode)
        assert cgroup_cleanup.main() == 1

    def test_main_logs_reaped_count_and_exits_zero(self, monkeypatch, capsys):
        monkeypatch.setattr(cgroup_cleanup, "_parent_is_systemd", lambda: True)
        monkeypatch.setattr(cgroup_cleanup, "_own_cgroup_path", lambda: "/x.slice/g.service")
        _wire_cgroup(monkeypatch, {777: ORPHAN_CMDLINE})

        assert cgroup_cleanup.main() == 0
        assert "reaped 1 leftover process(es)" in capsys.readouterr().err


class TestMaybeContainOwnCgroup:
    """Pre-boot containment: a restarted boot must not enter a cgroup full of leftovers."""

    @pytest.fixture(autouse=True)
    def _supervised(self, monkeypatch):
        monkeypatch.setenv("HERMES_SUPERVISED_CHILD", "1")
        monkeypatch.delenv("HERMES_S6_SUPERVISED_CHILD", raising=False)

    def _fake_pressure(self, monkeypatch, value):
        from hermes_cli import memory_pressure

        monkeypatch.setattr(memory_pressure, "own_cgroup_over_memory_high", lambda **_kw: value)

    def test_skips_when_not_supervised(self, monkeypatch):
        monkeypatch.delenv("HERMES_SUPERVISED_CHILD")

        def _explode(*_a, **_k):
            pytest.fail("a user's shell shares no unit cgroup with a previous generation")

        monkeypatch.setattr(cgroup_cleanup.os, "kill", _explode)
        monkeypatch.setattr(cgroup_cleanup, "_read_cgroup_pids", _explode)
        assert cgroup_cleanup.maybe_contain_own_cgroup() == 0

    def test_skips_when_within_high_or_no_boundary(self, monkeypatch):
        self._fake_pressure(monkeypatch, None)
        monkeypatch.setattr(cgroup_cleanup, "_read_cgroup_pids", lambda _p: pytest.fail("no probe, no reads"))
        assert cgroup_cleanup.maybe_contain_own_cgroup() == 0

    def test_skips_when_only_we_are_in_the_cgroup(self, monkeypatch):
        # Over memory.high on our own fresh demand is not a containment case.
        self._fake_pressure(monkeypatch, (4000 << 20, 3000 << 20))
        monkeypatch.setattr(cgroup_cleanup, "_own_cgroup_path", lambda: "/x.slice/g.service")
        monkeypatch.setattr(cgroup_cleanup, "_read_cgroup_pids", lambda _p: [os.getpid()])
        assert cgroup_cleanup.maybe_contain_own_cgroup() == 0

    def test_reaps_leftovers_before_boot(self, monkeypatch, capsys):
        self._fake_pressure(monkeypatch, (4000 << 20, 3000 << 20))
        monkeypatch.setattr(cgroup_cleanup, "_own_cgroup_path", lambda: "/x.slice/g.service")
        killed = _wire_cgroup(monkeypatch, {777: ORPHAN_CMDLINE, 888: BOMB_CMDLINE})

        assert cgroup_cleanup.maybe_contain_own_cgroup() == 2
        assert [pid for pid, _ in killed] == [777, 888]
        err = capsys.readouterr().err
        assert "above memory.high" in err and "pre-boot containment reaped 2" in err

    def test_live_gateway_is_left_but_bombs_die(self, monkeypatch, capsys):
        self._fake_pressure(monkeypatch, (4000 << 20, 3000 << 20))
        _install_fake_matcher(monkeypatch, {GATEWAY_CMDLINE: "run"})
        monkeypatch.setattr(cgroup_cleanup, "_own_cgroup_path", lambda: "/x.slice/g.service")
        killed = _wire_cgroup(monkeypatch, {777: GATEWAY_CMDLINE, 888: BOMB_CMDLINE})

        assert cgroup_cleanup.maybe_contain_own_cgroup() == 1
        assert [pid for pid, _ in killed] == [888]
        assert "live gateway runtime remains" in capsys.readouterr().err

    def test_never_raises(self, monkeypatch, capsys):
        from hermes_cli import memory_pressure

        def _broken(**_kw):
            raise RuntimeError("probe exploded")

        monkeypatch.setattr(memory_pressure, "own_cgroup_over_memory_high", _broken)
        assert cgroup_cleanup.maybe_contain_own_cgroup() == 0
        assert "containment skipped" in capsys.readouterr().err


class TestForegroundScopeSweep:
    """The ExecStopPost parity for foreground scopes (#70716): a SIGKILLed gateway
    leaves its long-lived command in ``hermes-fg-<pid>-*.scope``, which neither the
    unit's KillMode nor the cgroup reap reaches, and the next gateway has a new PID.

    The sweep enumerates those units and reads the PID out of each name, so it never
    consults a PID record: one can be cleaned by a concurrent status read or left naming
    the replacement gateway, while the unit name cannot lie about who issued it."""

    def test_sweep_stops_only_the_scopes_of_a_gone_pid(self, monkeypatch):
        import shutil
        import subprocess

        from terminal_backends import local

        live = os.getpid()  # this test process: alive on purpose
        # The sweep's own from-import binding: patching gateway.status misses it once imported.
        monkeypatch.setattr(local, "_pid_exists", lambda pid: pid == live)
        units = [
            "hermes-fg-4242-c0ffee01.scope",  # a gateway that is gone: its command stops
            f"hermes-fg-{live}-c0ffee02.scope",  # a live gateway: it keeps its command
            "hermes-fg-4242-c0ffee03.scope",  # the dead gateway's second command
            "hermes-fg-c0ffee04.scope",  # no PID in the name: never touched
            "hermes-pty-99.scope",  # another scope family entirely
        ]
        # Real `systemctl --user list-units --plain --no-legend` rows: the parser keeps column 1.
        listing = "".join(f"{u} loaded active running Scope for a command\n" for u in units).encode()
        stops: list[list[str]] = []

        def fake_run(argv, **_kw):
            if "list-units" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=listing, stderr=b"")
            stops.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

        monkeypatch.setattr(shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")
        monkeypatch.setattr(subprocess, "run", fake_run)

        assert cgroup_cleanup.reap_foreground_scopes() is True
        # --no-block: on the restart path a stop job for a SIGTERM-ignoring escapee must not
        # spend the unit's TimeoutStopSec.
        assert stops == [
            ["/usr/bin/systemctl", "--user", "--no-block", "stop", "hermes-fg-4242-c0ffee01.scope"],
            ["/usr/bin/systemctl", "--user", "--no-block", "stop", "hermes-fg-4242-c0ffee03.scope"],
        ]

    def test_main_sweeps_only_after_a_permitted_reap(self, monkeypatch):
        monkeypatch.setattr(cgroup_cleanup, "_parent_is_systemd", lambda: True)
        swept: list = []
        monkeypatch.setattr(cgroup_cleanup, "reap_foreground_scopes", lambda *a, **kw: swept.append(a))

        # Refusal path (a live gateway is in the cgroup): its scopes must survive.
        monkeypatch.setattr(cgroup_cleanup, "reap_cgroup", lambda *_a: (0, True))
        assert cgroup_cleanup.main() == 1
        assert swept == []

        monkeypatch.setattr(cgroup_cleanup, "reap_cgroup", lambda *_a: (0, False))
        assert cgroup_cleanup.main() == 0
        assert swept == [()]
