"""``OOMPolicy=continue`` on worker/probe scopes and its probe fallback (t_9f4d7230).

A child OOM kill inside a worker scope must not tear down the live worker.
systemd's ``DefaultOOMPolicy=stop`` stops the WHOLE scope when any process in
it is OOM-killed, so a healthy python worker dies as collateral whenever a
memory-hungry child (an MCP node server) is reaped by the kernel memcg OOM
killer — the fleet-wide card-killing death diagnosed in t_3d265682. Asking for
``OOMPolicy=continue`` contains the kill to the victim. Hosts whose systemd
rejects the property on transient scopes (systemd < 253, #102486) must keep the
scope itself and just launch with the default policy — the same drop-on-reject
shape as ``CPUWeight=``.
"""

import sys
from types import SimpleNamespace

import pytest

from gateway import systemd_scope  # nmm home of the scope family (moved out of terminal_backends.process_registry)
import tools.process_registry_cgroup as cgroup

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Linux-only: systemd-run scope probe")

_REJECT_STDERR = (
    b"Failed to start transient scope unit: Unknown assignment OOMPolicy=continue")


@pytest.fixture(autouse=True)
def _pristine_probe_state(monkeypatch):
    """Module-level probe state is process-global; restore it per test."""
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_RUN_NO_EXPAND", True)
    monkeypatch.setattr(cgroup, "_CPU_WEIGHT_REJECTED", False)
    monkeypatch.setattr(cgroup, "_OOM_POLICY_REJECTED", False)
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", None)
    monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_PROBED_AT", 0.0)
    monkeypatch.setattr("hermes_cli.config.read_raw_config", dict)


def _scope_properties() -> list[str]:
    argv = systemd_scope._systemd_scope_argv("/usr/bin/systemd-run", "u-test", "/bin/sh", "-c", "true")
    return [argv[i + 1] for i, v in enumerate(argv[:-1]) if v == "--property"]


class TestOomPolicyProperties:
    def test_continue_present_by_default(self):
        assert "OOMPolicy=continue" in _scope_properties()

    def test_rejected_flag_omits_the_property(self, monkeypatch):
        monkeypatch.setattr(cgroup, "_OOM_POLICY_REJECTED", True)
        props = _scope_properties()
        assert not any(p.startswith("OOMPolicy=") for p in props)
        # Memory isolation is untouched by the OOM policy knob.
        assert any(p.startswith("MemoryMax=") for p in props)

    def test_helper_returns_the_property_fragment(self):
        assert cgroup.oom_policy_properties() == ["--property", "OOMPolicy=continue"]

    def test_helper_empty_once_rejected(self, monkeypatch):
        monkeypatch.setattr(cgroup, "_OOM_POLICY_REJECTED", True)
        assert cgroup.oom_policy_properties() == []

    def test_optional_fragment_bundles_cpu_and_oom(self):
        # The single fragment _systemd_scope_argv splats (keeps the frozen file flat).
        frag = cgroup.optional_scope_properties()
        assert any(p == "CPUWeight=50" for p in frag[1::2])
        assert "OOMPolicy=continue" in frag


class TestRejectionNote:
    def test_note_is_sticky_and_exact(self):
        assert cgroup.note_oom_policy_rejection(_REJECT_STDERR) is True
        # Already sticky: an unrelated stderr must not re-note (and stays True).
        assert cgroup.note_oom_policy_rejection(b"anything else") is False
        assert cgroup._OOM_POLICY_REJECTED is True

    def test_combined_note_sets_both_flags_without_short_circuit(self):
        # A stderr rejecting BOTH properties in one pass: neither drop is masked.
        both = (b"Failed to set property CPUWeight: Invalid argument; "
                b"OOMPolicy=continue rejected")
        assert cgroup.note_scope_property_rejection(both) is True
        assert cgroup._CPU_WEIGHT_REJECTED is True
        assert cgroup._OOM_POLICY_REJECTED is True

    def test_combined_note_oom_only(self):
        assert cgroup.note_scope_property_rejection(_REJECT_STDERR) is True
        assert cgroup._OOM_POLICY_REJECTED is True
        assert cgroup._CPU_WEIGHT_REJECTED is False


class TestProbeFallback:
    def _stub_bus(self, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/systemd-run")
        monkeypatch.setattr(
            systemd_scope, "systemd_user_bus_env", lambda base_env=None: dict(base_env or {}))

    def test_oom_policy_rejection_drops_only_the_policy(self, monkeypatch):
        """First probe (with OOMPolicy) fails on the property; retry without it
        succeeds: scope stays AVAILABLE, policy stays dropped (sticky)."""
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if any("OOMPolicy" in str(a) for a in argv):
                return SimpleNamespace(returncode=1, stderr=_REJECT_STDERR)
            return SimpleNamespace(returncode=0, stderr=b"")

        monkeypatch.setattr("subprocess.run", fake_run)
        self._stub_bus(monkeypatch)

        assert systemd_scope._systemd_run_user_scope_available() is True
        assert len(calls) == 2
        assert any("OOMPolicy" in str(a) for a in calls[0])
        assert not any("OOMPolicy" in str(a) for a in calls[1])
        assert cgroup._OOM_POLICY_REJECTED is True

    def test_unrelated_failure_keeps_the_policy(self, monkeypatch):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            return SimpleNamespace(returncode=1, stderr=b"Bus API not reachable")

        monkeypatch.setattr("subprocess.run", fake_run)
        self._stub_bus(monkeypatch)

        assert systemd_scope._systemd_run_user_scope_available() is False
        assert len(calls) == 1  # no drop-retry for unrelated failures
        assert cgroup._OOM_POLICY_REJECTED is False

    def test_cpu_weight_rejection_still_drops_independently(self, monkeypatch):
        """Regression: the CPUWeight drop keeps working alongside OOMPolicy, and
        a host that rejects only CPUWeight leaves OOMPolicy=continue in place."""
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if any("CPUWeight" in str(a) for a in argv):
                return SimpleNamespace(
                    returncode=1, stderr=b"Failed to set property CPUWeight: Invalid argument")
            return SimpleNamespace(returncode=0, stderr=b"")

        monkeypatch.setattr("subprocess.run", fake_run)
        self._stub_bus(monkeypatch)

        assert systemd_scope._systemd_run_user_scope_available() is True
        assert len(calls) == 2
        assert cgroup._CPU_WEIGHT_REJECTED is True
        assert cgroup._OOM_POLICY_REJECTED is False  # this host accepts OOMPolicy
        assert any("OOMPolicy=continue" in str(a) for a in calls[1])