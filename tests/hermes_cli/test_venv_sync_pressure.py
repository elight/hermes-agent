"""The launch tail must not start minutes of building while memory is the hazard.

Incident t_5c732c6d receipts: a PM worker's BrokenPipeError at 17:22-17:24 and the
``an update is still running`` refusal at 17:24:56 were prepare_launch's repair
running inside an over-committed cgroup — the gateway could not boot at all while
the "rescue" burned page reclaim. These tests pin the deferral contract: under
pressure the tail/sync is deferred (marker stays owed, exit 0, lock untouched);
without pressure everything behaves exactly as before; stale dependencies without
a supervisor still sync (fixing a broken venv is not optional work).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from hermes_cli import memory_pressure, venv_sync


@pytest.fixture
def launch_root(tmp_path, monkeypatch):
    """A self-managed checkout fixture shaped like test_venv_current_launch."""
    import pm

    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname='example'\n", encoding="utf-8")
    (root / "install-stamp.json").write_text('{"updateMechanism": "self"}', encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    monkeypatch.delenv("HERMES_SUPERVISED_CHILD", raising=False)
    monkeypatch.delenv("HERMES_S6_SUPERVISED_CHILD", raising=False)
    published: list = []
    contained: list = []
    monkeypatch.setattr(venv_sync, "publish_launchers", lambda root: published.append(root))
    # Containment must not touch this test process's real cgroup; the tests record it.
    from gateway import cgroup_cleanup as _cc

    monkeypatch.setattr(_cc, "maybe_contain_own_cgroup", lambda: contained.append(root))
    return root, published, contained, monkeypatch


def _fake_lock(monkeypatch, *, acquired: bool = False) -> list:
    """Replace UpdateLock so a lock refusal is observable and never real."""
    from hermes_cli import update_lock

    built: list = []

    class _Lock:
        def __init__(self, **kwargs):
            built.append(kwargs)
            self.acquired = acquired

        def acquire(self):
            return acquired

        def acquire_checkout(self, _root):
            return acquired

        def release(self):
            pass

    monkeypatch.setattr(update_lock, "UpdateLock", _Lock)
    return built


def _pressure(monkeypatch, reason):
    monkeypatch.setattr(memory_pressure, "heavy_build_deferral_reason", lambda **_kw: reason)


class TestPrepareLaunchPressure:
    def test_owed_tail_defers_under_pressure_and_never_touches_the_lock(self, launch_root, monkeypatch, capsys):
        root, published, contained, monkeypatch = launch_root
        import pm

        monkeypatch.setattr(pm, "venv_is_current", lambda **_kw: True)
        marker = venv_sync.completion_pending_path(root)  # the tail is owed
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        built = _fake_lock(monkeypatch)
        _pressure(monkeypatch, "memory PSI some avg10 is 90.0")

        assert venv_sync.prepare_launch(root, []) is None
        assert built == [] and published == []  # no lock claim, no relaunch machinery
        assert contained == [root]  # containment runs BEFORE any heavy boot work, deferral or not
        err = capsys.readouterr().err
        assert "deferring the update tail" in err and "booting on the previous dependencies" in err

    def test_without_pressure_the_tail_is_owed_exactly_as_before(self, launch_root, monkeypatch):
        # Control: no pressure -> the lock is claimed as today (refusal path intact).
        root, _published, _contained, monkeypatch = launch_root
        import pm

        monkeypatch.setattr(pm, "venv_is_current", lambda **_kw: True)
        marker = venv_sync.completion_pending_path(root)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        built = _fake_lock(monkeypatch, acquired=False)
        _pressure(monkeypatch, None)

        with pytest.raises(RuntimeError, match="an update is still running"):
            venv_sync.prepare_launch(root, [])
        assert built  # reached the lock — the incident's refusal, unsuppressed

    def test_stale_dependencies_under_pressure_still_sync_for_a_user_launch(self, launch_root, monkeypatch):
        # A plain launch fixing a stale venv is not optional work: pressure must
        # not leave the user on an install built for another interpreter.
        root, _published, _contained, monkeypatch = launch_root
        import pm

        monkeypatch.setattr(pm, "venv_is_current", lambda **_kw: False)
        built = _fake_lock(monkeypatch, acquired=False)
        _pressure(monkeypatch, "host MemAvailable is in the critical tier")

        with pytest.raises(RuntimeError, match="an update is still running"):
            venv_sync.prepare_launch(root, [])
        assert built

    def test_supervised_boot_defers_the_sync_under_pressure(self, launch_root, monkeypatch, capsys):
        # The incident shape: a supervised gateway boot, dependencies stale, the
        # whole multi-minute repair ahead of it. Boot now; the marker keeps it owed.
        root, published, contained, monkeypatch = launch_root
        import pm

        monkeypatch.setattr(pm, "venv_is_current", lambda **_kw: False)
        monkeypatch.setenv("HERMES_SUPERVISED_CHILD", "1")
        built = _fake_lock(monkeypatch)
        _pressure(monkeypatch, "cgroup memory.current 4000 MiB is above memory.high 3000 MiB")

        assert venv_sync.prepare_launch(root, []) is None
        assert built == [] and published == []
        assert contained == [root]
        err = capsys.readouterr().err
        assert "deferring the dependency sync" in err and "previous dependencies" in err

    def test_a_broken_probe_never_blocks_a_launch(self, monkeypatch):
        def _broken(**_kw):
            raise RuntimeError("probe exploded")

        monkeypatch.setattr(memory_pressure, "heavy_build_deferral_reason", _broken)
        assert venv_sync._memory_pressure_deferral(current=True) is None

    def test_defers_only_when_a_says_so(self, monkeypatch):
        _pressure(monkeypatch, None)
        assert venv_sync._memory_pressure_deferral(current=True) is None
        _pressure(monkeypatch, "cgroup is over memory.high")
        line = venv_sync._memory_pressure_deferral(current=True)
        assert line is not None and "deferring the update tail" in line


class TestProbeIsStdlibOnly:
    """memory_pressure is imported before site-packages exist; it must import under -I -S."""

    def test_bare_import_and_fail_open_answers(self, tmp_path):
        import subprocess

        program = (
            f"import sys; sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})\n"
            "from hermes_cli import memory_pressure as mp\n"
            "assert 'pm' not in sys.modules\n"
            "mp.own_cgroup_dir()\n"
            "print(mp.host_memory_critical(), mp.memory_psi_some_avg10(), mp.heavy_build_deferral_reason())\n"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-c", program],
            capture_output=True, text=True, timeout=60, check=False,  # returncode is the assertion
        )
        assert result.returncode == 0, result.stderr
        # Whatever the host says, the probes answer without raising; 'False None ...'
        # or values — only the non-crash is contract (the host is not a fixture).
        assert result.stdout.strip()

    def test_thresholds_are_not_host_dependent(self, tmp_path, monkeypatch):
        # Point every path at a fake procfs so the tiers are exercised exactly.
        fake = tmp_path / "proc"
        fake.mkdir()
        (fake / "meminfo").write_text("MemTotal:       32768000 kB\nMemFree:  1000000 kB\nMemAvailable:   32000000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
        assert memory_pressure.host_memory_critical(fake / "meminfo") is None
        (fake / "meminfo").write_text("MemTotal:       32768000 kB\nMemAvailable:   65535 kB\n")
        assert memory_pressure.host_memory_critical(fake / "meminfo") is not None  # <64 MiB
        (fake / "meminfo").write_text("MemTotal:       32768000 kB\nMemAvailable:   60000 kB\n")
        assert memory_pressure.host_memory_critical(fake / "meminfo") is not None  # <5% too
        (fake / "meminfo").write_text("MemTotal:       32768000 kB\n")  # no MemAvailable line
        assert memory_pressure.host_memory_critical(fake / "meminfo") is None
        assert memory_pressure.host_memory_critical(fake / "missing") is None

        psi = tmp_path / "pressure"
        psi.write_text("some avg10=71.20 avg60=40.00 avg300=10.00 total=123456\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
        assert memory_pressure.memory_psi_some_avg10(psi) == pytest.approx(71.20)
        psi.write_text("some avg10=4.00 avg60=2.00 avg300=1.00 total=9\n")
        assert memory_pressure.memory_psi_some_avg10(psi) == pytest.approx(4.0)
        assert memory_pressure.memory_psi_some_avg10(tmp_path / "nope") is None

    def test_over_memory_high_semantics(self, tmp_path):
        cg = tmp_path / "cgroup"
        cg.mkdir()
        assert memory_pressure.own_cgroup_over_memory_high(cg) is None  # no boundary file
        (cg / "memory.current").write_text("4194304000\n")
        assert memory_pressure.own_cgroup_over_memory_high(cg) is None  # high missing = no throttle
        (cg / "memory.high").write_text("max\n")
        assert memory_pressure.own_cgroup_over_memory_high(cg) is None  # 'max' = unlimited
        (cg / "memory.high").write_text("3145728000\n")
        assert memory_pressure.own_cgroup_over_memory_high(cg) == (4194304000, 3145728000)
        (cg / "memory.current").write_text("3145728000\n")
        assert memory_pressure.own_cgroup_over_memory_high(cg) is None  # at, not above

    def test_heavy_build_deferral_reason_combines_signals(self, monkeypatch, tmp_path):
        monkeypatch.setattr(memory_pressure, "own_cgroup_over_memory_high", lambda *a, **_kw: None)
        monkeypatch.setattr(memory_pressure, "host_memory_critical", lambda *a, **_kw: None)
        monkeypatch.setattr(memory_pressure, "memory_psi_some_avg10", lambda *a, **_kw: None)
        assert memory_pressure.heavy_build_deferral_reason() is None
        monkeypatch.setattr(memory_pressure, "memory_psi_some_avg10", lambda *a, **_kw: 49.9)
        assert memory_pressure.heavy_build_deferral_reason() is None
        monkeypatch.setattr(memory_pressure, "memory_psi_some_avg10", lambda *a, **_kw: 50.0)
        reason = memory_pressure.heavy_build_deferral_reason()
        assert reason is not None and "PSI" in reason
        monkeypatch.setattr(memory_pressure, "memory_psi_some_avg10", lambda *a, **_kw: None)
        monkeypatch.setattr(memory_pressure, "host_memory_critical",
                            lambda *a, **_kw: "host MemAvailable=32 MiB is critical")
        reason = memory_pressure.heavy_build_deferral_reason()
        assert reason is not None and "MemAvailable" in reason
        monkeypatch.setattr(memory_pressure, "host_memory_critical", lambda *a, **_kw: None)
        monkeypatch.setattr(memory_pressure, "own_cgroup_over_memory_high",
                            lambda *a, **_kw: (4 << 30, 3 << 30))
        reason = memory_pressure.heavy_build_deferral_reason()
        assert reason is not None and "memory.high" in reason
