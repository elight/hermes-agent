"""``CPUWeight=`` on worker/probe scopes and its probe fallback (t_bf3a5f0f).

Worker scopes ask for half the default CPU weight so the voice path's
gateway/serve slice wins arbitration under contention; hosts whose systemd
rejects the property must keep the scope itself and just launch unweighted
(the same drop-on-reject pattern as ``--expand-environment``)."""

import sys
from types import SimpleNamespace

import pytest

from gateway import systemd_scope
import tools.process_registry_cgroup as cgroup

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Linux-only: systemd-run scope probe")


@pytest.fixture(autouse=True)
def _pristine_probe_state(monkeypatch):
    """Module-level probe state is process-global; restore it per test."""
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_RUN_NO_EXPAND", True)
    monkeypatch.setattr(cgroup, "_CPU_WEIGHT_REJECTED", False)
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", None)
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_PROBED_AT", 0.0)


def _scope_properties() -> list[str]:
    argv = systemd_scope._systemd_scope_argv("/usr/bin/systemd-run", "u-test", "/bin/sh", "-c", "true")
    return [argv[i + 1] for i, v in enumerate(argv[:-1]) if v == "--property"]


class TestWorkerCpuWeightConfig:
    def test_unset_reads_the_50_default(self, monkeypatch):
        monkeypatch.setattr("hermes_cli.config.read_raw_config", dict)
        assert cgroup._worker_cpu_weight() == 50

    def test_zero_disables(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.config.read_raw_config",
            lambda: {"process": {"worker_cpu_weight": 0}})
        assert cgroup._worker_cpu_weight() == 0

    def test_negative_disables(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.config.read_raw_config",
            lambda: {"process": {"worker_cpu_weight": -7}})
        assert cgroup._worker_cpu_weight() == 0

    def test_clamped_to_systemds_maximum(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.config.read_raw_config",
            lambda: {"process": {"worker_cpu_weight": 999999}})
        assert cgroup._worker_cpu_weight() == 10000

    def test_broken_config_falls_back_to_the_default(self, monkeypatch):
        def boom():
            raise RuntimeError("unparseable config.yaml")

        monkeypatch.setattr("hermes_cli.config.read_raw_config", boom)
        assert cgroup._worker_cpu_weight() == 50


class TestScopeArgv:
    def test_weight_present_by_default(self, monkeypatch):
        monkeypatch.setattr("hermes_cli.config.read_raw_config", dict)
        assert "CPUWeight=50" in _scope_properties()

    def test_configured_weight_emitted(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.config.read_raw_config",
            lambda: {"process": {"worker_cpu_weight": 200}})
        assert "CPUWeight=200" in _scope_properties()

    def test_zero_weight_omits_the_property(self, monkeypatch):
        monkeypatch.setattr(
            "hermes_cli.config.read_raw_config",
            lambda: {"process": {"worker_cpu_weight": 0}})
        props = _scope_properties()
        assert not any(p.startswith("CPUWeight=") for p in props)
        # Memory isolation is untouched by the CPU knob.
        assert any(p.startswith("MemoryMax=") for p in props)

    def test_rejected_flag_omits_the_property(self, monkeypatch):
        monkeypatch.setattr("hermes_cli.config.read_raw_config", dict)
        monkeypatch.setattr(cgroup, "_CPU_WEIGHT_REJECTED", True)
        props = _scope_properties()
        assert not any(p.startswith("CPUWeight=") for p in props)


class TestProbeFallback:
    def test_cpu_weight_rejection_drops_only_the_weight(self, monkeypatch):
        """First probe (with CPUWeight) fails on the property; retry without
        it succeeds: scope stays AVAILABLE, weight stays dropped (sticky)."""
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if any("CPUWeight" in str(a) for a in argv):
                return SimpleNamespace(
                    returncode=1, stderr=b"Failed to set property CPUWeight: Invalid argument")
            return SimpleNamespace(returncode=0, stderr=b"")

        monkeypatch.setattr("subprocess.run", fake_run)
        monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
        monkeypatch.setattr(systemd_scope, "systemd_user_bus_env", lambda base_env=None: dict(base_env or {}))

        assert systemd_scope._systemd_run_user_scope_available() is True
        assert len(calls) == 2
        assert any("CPUWeight" in str(a) for a in calls[0])
        assert not any("CPUWeight" in str(a) for a in calls[1])
        assert cgroup._CPU_WEIGHT_REJECTED is True

    def test_rejection_note_is_sticky_and_exact(self):
        assert cgroup.note_cpu_weight_rejection(b"unknown assignment CPUWeight=50") is True
        assert cgroup.note_cpu_weight_rejection(b"anything else") is False  # already sticky

    def test_unrelated_failure_keeps_the_weight(self, monkeypatch):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return SimpleNamespace(returncode=1, stderr=b"Bus API not reachable")

        monkeypatch.setattr("subprocess.run", fake_run)
        monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
        monkeypatch.setattr(systemd_scope, "systemd_user_bus_env", lambda base_env=None: dict(base_env or {}))

        assert systemd_scope._systemd_run_user_scope_available() is False
        assert len(calls) == 1  # no drop-retry for unrelated failures
        assert cgroup._CPU_WEIGHT_REJECTED is False

    def test_expand_environment_rejection_still_first(self, monkeypatch):
        """Regression: the original systemd<254 dance keeps working alongside
        the new branch (drop expand-environment, retry, succeed)."""
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if "--expand-environment=no" in argv:
                return SimpleNamespace(returncode=1, stderr=b"Unknown option --expand-environment")
            return SimpleNamespace(returncode=0, stderr=b"")

        monkeypatch.setattr("subprocess.run", fake_run)
        monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
        monkeypatch.setattr(systemd_scope, "systemd_user_bus_env", lambda base_env=None: dict(base_env or {}))

        assert systemd_scope._systemd_run_user_scope_available() is True
        assert systemd_scope._SYSTEMD_RUN_NO_EXPAND is False
        assert cgroup._CPU_WEIGHT_REJECTED is False
        assert len(calls) == 2
