"""Writer identity: which MONITORED unit owns this process (card t_3fe745ab).

The identity source is the kernel's cgroup placement, not the argv subcommand tail.
The argv token (t_e6042319 decision A) was a leaky proxy for the unit manager's
declaration: the hermes-test rig's long-lived ``dashboard --isolated`` process
(hermes-test-serve.service) declared "serve", won the ``.hermes-perf-serve.lock``
lane at its first observe and starved the production daemon's whole registry out of
Prometheus for 1.5 days (raw log: 16,705 profiles.list / 11,050 /api/sessions;
export: 5 /api/health pings). Placement is per-unit and unforgeable — kernel-written,
never typed by the process. Self-contained per package law; the sibling modules keep
their own identity fixtures.
"""

import sys

import pytest

import perf_metrics

# Measured LIVE 2026-12-17 from /proc/<MainPID>/cgroup of the two user units.
# Pinned by test: if a unit's name changes, the _MONITORED_UNITS map in perf_metrics
# must change with it.
_GATEWAY_CGROUP = ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
                   "hermes-gateway.service")
_SERVE_CGROUP = ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
                 "hermes-serve.service")
# The rig unit that starved the lane (a THIRD unit running the dashboard
# subcommand) and a kanban worker scope: both must get NO identity.
_RIG_CGROUP = ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
               "hermes-test-serve.service")
_WORKER_CGROUP = ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
                  "hermes-worker-session-g3949064-s-05bca5a5b28b.scope")


def _set_cgroup(monkeypatch, tmp_path, line):
    """Point the identity read at one fixture cgroup file (seam: ``_CGROUP_PATH``)."""
    path = tmp_path / "cgroup.txt"
    path.write_text(line + "\n", encoding="utf-8")
    monkeypatch.setattr(perf_metrics, "_CGROUP_PATH", str(path))


def test_process_identity_is_the_monitored_unit_not_the_argv_token(tmp_path, monkeypatch):
    # Fail-closed: no monitored unit in the placement -> None -> never a writer.
    # The rig unit is the incident's shape: a THIRD unit running the same dashboard
    # subcommand.
    _set_cgroup(monkeypatch, tmp_path, _SERVE_CGROUP)
    assert perf_metrics.process_identity() == "serve"
    _set_cgroup(monkeypatch, tmp_path, _GATEWAY_CGROUP)
    assert perf_metrics.process_identity() == "gateway"
    for line in (_RIG_CGROUP, _WORKER_CGROUP,
                 "0::/user.slice/user-1000.slice/user@1000.service/session-1.scope",
                 "0::/", ""):
        _set_cgroup(monkeypatch, tmp_path, line)
        assert perf_metrics.process_identity() is None, line
    # A missing /proc (Windows, containerized surfaces) is the same fail-closed
    # shape — no placement, no identity, no writer.
    monkeypatch.setattr(perf_metrics, "_CGROUP_PATH", str(tmp_path / "missing"))
    assert perf_metrics.process_identity() is None
    # cgroup v1 line shape parses the same way.
    _set_cgroup(monkeypatch, tmp_path,
                "12:pids:/user.slice/user-1000.slice/user@1000.service/app.slice/"
                "hermes-gateway.service")
    assert perf_metrics.process_identity() == "gateway"


def test_rig_argv_shape_gets_no_identity(tmp_path, monkeypatch):
    # The rig's argv — `--profile` stripped by the CLI pre-parse
    # (hermes_cli/main.py _apply_profile_override) — is EXACTLY the production
    # serve's tail; identity must not follow it. The placement disqualifies it.
    monkeypatch.setattr(sys, "argv",
                        ["hermes", "dashboard", "--isolated", "--skip-build",
                         "--host", "127.0.0.1", "--port", "10119"])
    _set_cgroup(monkeypatch, tmp_path, _RIG_CGROUP)
    assert perf_metrics.process_identity() is None