"""Provider-path breaker state in the always-on metrics (card t_d5ba90d8).

``agent/provider_locks.py`` already refuses every dial on a closed egress path and reopens
itself when the provider's reset time passes. What nothing could answer until now was the
operator's question from OUTSIDE a chat turn: "how many paths are closed right now, and for
how long?" These gauges answer it through the ADR-293 textfile pipeline, so the
"Open provider paths" panel on the hermes-agent perf dashboard draws from the same scrape as
the perf histograms.

Contract pinned here:
* ``hermes_provider_lock_open{path,class,proc}`` = 1 — one series per CLOSED path this
  daemon sees; absence of the family's samples means nothing is closed (never "unknown").
* ``hermes_provider_lock_age_seconds`` / ``hermes_provider_lock_expires_in_seconds`` — the
  age of the closure and the time left on a transient one. The expiry series is ABSENT for
  a ``billing`` lock, which has no expiry: it waits for ``hermes providers --reopen``.
* ``hermes_provider_locks_open{proc}`` — always rendered, 0 included. That constant floor
  is what lets a dashboard tell "no path is closed" apart from "the exporter is not
  deployed": the freshness panel covers a dead writer; this distinguishes zero from absent.
* Reading the state must never fail the registry render: a breaker family that cannot be
  read lands in ``hermes_perf_metrics_failures_total``, the same visible channel every
  other perf_metrics failure uses.
"""

import json
import sys
import time
from types import SimpleNamespace

import pytest

import perf_metrics
import provider_lock_metrics

GATEWAY_ARGV = ["hermes", "gateway", "run"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Hermetic Hermes home (same seam tests/agent/test_provider_locks.py uses)."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    return hermes_home


@pytest.fixture
def metrics(monkeypatch):
    """Fresh perf registry under the gateway identity (mirrors test_perf_telemetry)."""
    monkeypatch.setattr(perf_metrics.sys, "argv", list(GATEWAY_ARGV))
    perf_metrics.reset()
    monkeypatch.setattr(perf_metrics, "_writer_started", True)
    yield perf_metrics
    perf_metrics.reset()


def _write_raw(home, name, *, path, lock_class, locked_at, expires_at=None):
    """One lock file written raw, so locked_at/expires_at are exact in assertions."""
    lock_dir = home / "providers"
    lock_dir.mkdir(parents=True, exist_ok=True)
    (lock_dir / f"{name}.lock").write_text(json.dumps({
        "path": path, "class": lock_class, "reason": "test fixture",
        "source": "test", "locked_at": locked_at, "component": "test",
        "expires_at": expires_at,
    }), encoding="utf-8")


def _lines(text, family):
    return [ln for ln in text.splitlines() if ln.startswith(f"{family}{ '{' }")]


class TestRenderLines:
    def test_no_locks_renders_only_the_zero_floor(self, home):
        lines = provider_lock_metrics.render_lines(proc="gateway")
        body = "\n".join(lines)
        assert 'hermes_provider_locks_open{proc="gateway"} 0' in body
        assert not _lines(body, "hermes_provider_lock_open")
        assert not _lines(body, "hermes_provider_lock_age_seconds")
        assert not _lines(body, "hermes_provider_lock_expires_in_seconds")

    def test_transient_lock_renders_open_age_expiry_and_total(self, home):
        now = time.time()
        _write_raw(home, "claude-sub", path="claude-sub", lock_class="rate_limit",
                   locked_at=now - 120.0, expires_at=now + 1800.0)
        body = "\n".join(provider_lock_metrics.render_lines(proc="gateway"))
        assert ('hermes_provider_lock_open{path="claude-sub",class="rate_limit",'
                'proc="gateway"} 1') in body
        age = next(ln for ln in _lines(body, "hermes_provider_lock_age_seconds")
                   if 'path="claude-sub"' in ln)
        assert 110.0 < float(age.rsplit(" ", 1)[1]) < 130.0
        expiry = next(ln for ln in _lines(body, "hermes_provider_lock_expires_in_seconds")
                      if 'path="claude-sub"' in ln)
        assert 1780.0 < float(expiry.rsplit(" ", 1)[1]) < 1810.0
        assert 'hermes_provider_locks_open{proc="gateway"} 1' in body

    def test_billing_lock_omits_the_expiry_series(self, home):
        _write_raw(home, "openrouter", path="openrouter", lock_class="billing",
                   locked_at=time.time() - 60.0)
        body = "\n".join(provider_lock_metrics.render_lines(proc="gateway"))
        assert ('hermes_provider_lock_open{path="openrouter",class="billing",'
                'proc="gateway"} 1') in body
        assert 'hermes_provider_locks_open{proc="gateway"} 1' in body
        assert not _lines(body, "hermes_provider_lock_expires_in_seconds")

    def test_expired_lock_is_absent_and_the_floor_reads_zero(self, home):
        _write_raw(home, "claude-sub", path="claude-sub", lock_class="rate_limit",
                   locked_at=time.time() - 7200.0, expires_at=time.time() - 60.0)
        body = "\n".join(provider_lock_metrics.render_lines(proc="gateway"))
        assert not _lines(body, "hermes_provider_lock_open")
        assert 'hermes_provider_locks_open{proc="gateway"} 0' in body
        # The auto-close seam (list_locks deleting on read) is the breaker's own semantics;
        # rendering rides it, it does not reimplement it.
        assert not (home / "providers" / "claude-sub.lock").exists()

    def test_clock_skew_never_renders_negative_gauges(self, home):
        # locked_at slightly in the future and an expiry a hair ahead: age clamps at 0,
        # expires_in stays >= 0. Gauges are never negative.
        now = time.time()
        _write_raw(home, "claude-sub", path="claude-sub", lock_class="rate_limit",
                   locked_at=now + 5.0, expires_at=now + 0.001)
        body = "\n".join(provider_lock_metrics.render_lines(proc="gateway"))
        for ln in _lines(body, "hermes_provider_lock_age_seconds") + \
                _lines(body, "hermes_provider_lock_expires_in_seconds"):
            assert float(ln.rsplit(" ", 1)[1]) >= 0.0

    def test_label_values_are_escaped_not_injected(self, home):
        _write_raw(home, "weird", path='a"b\\c', lock_class="x\\y",
                   locked_at=time.time() - 5.0)
        body = "\n".join(provider_lock_metrics.render_lines(proc="gateway"))
        assert 'path="a\\"b\\\\c"' in body
        assert 'class="x\\\\y"' in body
        # An unescaped quote would have forged a label boundary.
        assert 'path="a"b' not in body

    def test_cap_keeps_the_newest_breakdown_but_counts_everything(self, home, monkeypatch):
        monkeypatch.setattr(provider_lock_metrics, "_LOCK_SERIES_CAP", 4)
        monkeypatch.setattr(provider_lock_metrics, "_cap_warned", False)
        now = time.time()
        for i in range(6):
            _write_raw(home, f"path{i}", path=f"path{i}", lock_class="rate_limit",
                       locked_at=now - 100 + i)  # path5 is the newest
        body = "\n".join(provider_lock_metrics.render_lines(proc="gateway"))
        opens = _lines(body, "hermes_provider_lock_open")
        assert len(opens) == 4
        assert 'path="path5"' in body and 'path="path4"' in body
        assert 'path="path0"' not in body  # the OLDEST are the ones dropped from the list
        assert 'hermes_provider_locks_open{proc="gateway"} 6' in body

    def test_import_or_read_failure_propagates_to_the_caller(self, home, monkeypatch):
        def boom():
            raise RuntimeError("lock dir on fire")
        monkeypatch.setitem(sys.modules, "agent.provider_locks",
                            SimpleNamespace(list_locks=boom))
        with pytest.raises(RuntimeError, match="lock dir on fire"):
            provider_lock_metrics.render_lines(proc="gateway")


class TestPerfRegistryIntegration:
    def test_render_carries_the_lock_family_alongside_perf_series(
            self, home, metrics, monkeypatch):
        monkeypatch.setattr(metrics, "_OUT_DEFAULT", str(home / "metrics" / "x.prom"))
        metrics.observe(kind="request", proto="http", surface="api", op="/api/x", ms=5.0)
        _write_raw(home, "claude-sub", path="claude-sub", lock_class="rate_limit",
                   locked_at=time.time() - 10.0, expires_at=time.time() + 600.0)
        text = metrics.render()
        assert 'hermes_provider_lock_open{path="claude-sub",class="rate_limit",' \
               'proc="gateway"} 1' in text
        assert 'hermes_provider_locks_open{proc="gateway"} 1' in text
        assert "hermes_perf_request_duration_seconds_count" in text

    def test_lock_read_failure_never_fails_the_render_but_is_counted(
            self, home, metrics, monkeypatch):
        def boom():
            raise RuntimeError("venv is mid-rebuild")
        monkeypatch.setitem(sys.modules, "agent.provider_locks",
                            SimpleNamespace(list_locks=boom))
        text = metrics.render()  # must not raise: the registry is the monitored product
        assert 'hermes_perf_metrics_failures_total{proc="gateway"} 1' in text
        assert "# TYPE hermes_perf_request_duration_seconds histogram" in text
        # The floor is also gone with the read failure — no half-rendered lock family.
        assert "hermes_provider_locks_open{" not in text

    def test_write_textfile_ships_the_floor_to_the_collector_file(
            self, home, metrics, monkeypatch, tmp_path):
        out = tmp_path / "hermes-perf-gateway.prom"
        monkeypatch.setattr(metrics, "_OUT_DEFAULT", str(home / "metrics" / "x.prom"))
        assert metrics.write_textfile(out) is True
        body = out.read_text(encoding="utf-8")
        assert 'hermes_provider_locks_open{proc="gateway"} 0' in body
