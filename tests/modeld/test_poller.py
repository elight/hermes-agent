"""Poll-loop tests: cadence, backoff, recovery, stale-serving, restart-stability.

Card t_2e2779ad acceptance items covered here:
- poll cadence ~2s per upstream (proved at compressed timing: cadence
  parameter drives the loop; the live 2s cadence proof runs against gpud
  and lands in the PR body);
- upstream down -> exponential backoff capped at max_backoff,
  upstream_ok:false, LAST warm list keeps serving (stale beats empty);
- daemon restart repopulates and the content etag is byte-stable.
"""

import time

from tests.modeld.conftest import OK_BODY_A, BlockingAdapter


def _wait_row(daemon_handle, slug, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = daemon_handle.daemon.store.get(slug)
        if row is not None and predicate(row):
            return row
        time.sleep(0.02)
    raise AssertionError(f"predicate never satisfied for {slug!r}")


def test_poll_cadence_hits_upstream_at_the_configured_interval(
    daemon_factory, mock_upstream
):
    interval = 0.05
    daemon = daemon_factory({"gpud": mock_upstream.base_url}, poll_interval=interval)
    daemon.await_ready("gpud")
    # Cadence = polls SENT, not bodies fetched: with the honest mock the
    # steady-state poll is a 304 that carries no body, so hits would sit at
    # zero while the loop keeps its interval perfectly.
    start = mock_upstream.requests
    t0 = time.monotonic()
    time.sleep(interval * 8)  # health: allow HX013 -- the cadence IS the behaviour
    elapsed = time.monotonic() - t0
    taken = mock_upstream.requests - start
    # Generous scheduling slack: roughly elapsed/interval ticks, bounded.
    expected = elapsed / interval
    assert taken >= 2, f"only {taken} polls in {elapsed:.2f}s"
    assert taken <= expected * 2 + 2, f"{taken} polls vs expected ~{expected:.1f}"


def test_backoff_limits_polls_during_outage_and_recovers(daemon_factory, mock_upstream):
    daemon = daemon_factory(
        {"gpud": mock_upstream.base_url}, poll_interval=0.02, max_backoff=0.2
    )
    daemon.await_ready("gpud")
    mock_upstream.set_failing(True)
    _wait_row(daemon, "gpud", lambda r: r.upstream_ok is False)
    start_requests = mock_upstream.requests
    time.sleep(1.0)  # health: allow HX013 -- the outage window IS the behaviour tested
    outage_polls = mock_upstream.requests - start_requests
    # 1s at 0.02s cadence would be ~50 polls; with doubling backoff capped at
    # 0.2s it must be at most ~1 + 0.98/0.2 ≈ 6 (plus scheduling slack).
    assert outage_polls <= 8, f"backoff not engaging: {outage_polls} polls in 1s outage"
    # The stale list keeps serving during the outage.
    status, _headers, body = daemon.request("/providers/gpud/models")
    assert status == 200
    assert body == OK_BODY_A

    # Recovery: upstream_ok flips back and the poll loop resumes.
    mock_upstream.set_failing(False)
    _wait_row(daemon, "gpud", lambda r: r.upstream_ok is True, timeout=3.0)


def test_restart_repopulates_and_etag_is_content_stable(daemon_factory, mock_upstream):
    daemon_a = daemon_factory({"gpud": mock_upstream.base_url})
    row_a = daemon_a.await_ready("gpud")
    daemon_a.stop()

    daemon_b = daemon_factory({"gpud": mock_upstream.base_url})
    row_b = daemon_b.await_ready("gpud")
    assert row_b.body == row_a.body
    assert row_b.etag == row_a.etag  # content hash -> restart-stable


def test_health_age_s_is_null_before_any_contact(daemon_factory):
    # A poll that blocks forever parks the row in the never-contacted state:
    # no timing races, and /health must render it as nulls, not zeros.
    adapter = BlockingAdapter("gpud", "http://127.0.0.1:1/v1")
    daemon = daemon_factory(
        {"gpud": "http://127.0.0.1:1/v1"}, adapters={"gpud": adapter}
    )
    _s, _h, payload = daemon.get_json("/health")
    entry = payload["serves"][0]
    assert entry["slug"] == "gpud"
    assert entry["age_s"] is None
    assert entry["etag"] is None
    assert entry["last_updated"] is None
    assert entry["upstream_ok"] is None
    adapter.release()


def test_health_age_s_tracks_fresh_contact(daemon_factory, mock_upstream):
    # Steady state with a 50ms cadence: age_s must be a small non-negative
    # number. Growth itself is last_contact arithmetic (covered by the
    # health-shape and outage tests); asserting it live would race the poller.
    daemon = daemon_factory({"gpud": mock_upstream.base_url}, poll_interval=0.05)
    daemon.await_ready("gpud")
    _s, _h, payload = daemon.get_json("/health")
    age = payload["serves"][0]["age_s"]
    assert age is not None
    assert 0.0 <= age < 5.0
