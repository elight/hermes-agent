"""Reconnect backoff cap (30 min) and the one-shot cap announcement (#t_ce243dee).

Incident (t_fcc0463e, 2026-11-19): the matrix homeserver moved to a node whose login limiter
allows ~1 login per 5 min per IP; three matrix adapters pinned at the old 300 s cap retried
exactly on that window and kept the limiter permanently primed (69 x 429). The cap is now 30 min,
and per the self-announcing-suppression doctrine (ADR-235, "no suppression without a line saying
so") the watcher says so ONCE when a platform reaches the cap, and recovery is announced when the
platform connects. Both ends of that contract are pinned here against the real
``_bump_reconnect_backoff`` / ``_install_reconnected_adapter``.
"""
import logging
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.run import GatewayRunner, _RECONNECT_BACKOFF_CAP, _reconnect_backoff
from tests.gateway.test_platform_reconnect import StubAdapter, _make_runner

CAP_LINE = "persistently failing"
RECOVERY_LINE = "reconnected successfully"


def _queue_entry(runner):
    return runner._reconnect_queue_entry(
        Platform.TELEGRAM, StubAdapter(), PlatformConfig(enabled=True, token="t"), attempts=0, delay=0,
    )


def _bump_to_cap(runner, info, caplog):
    """Drive every attempt up to the cap; return the list of backoffs the watcher scheduled."""
    with caplog.at_level(logging.INFO):
        return [
            runner._bump_reconnect_backoff(Platform.TELEGRAM, info, attempt, "test_error", "dial refused")
            for attempt in range(1, 13)
        ]


def _cap_lines(caplog):
    return [r for r in caplog.records if CAP_LINE in r.getMessage()]


def test_backoff_ladder_doubles_until_the_cap_and_stops():
    """The ladder doubles from 30s and stops growing at the cap (defect: a runaway ladder must
    not keep doubling into hours — the provider limiter needs a bound, not a curve)."""
    ladder = [_reconnect_backoff(attempt) for attempt in range(1, 13)]
    assert ladder == [30, 60, 120, 240, 480, 960, 1800, 1800, 1800, 1800, 1800, 1800]
    assert _RECONNECT_BACKOFF_CAP == 1800
    assert _reconnect_backoff(64) == _RECONNECT_BACKOFF_CAP, "the cap must hold for any attempt count"


def test_cap_warning_announces_once_per_failing_episode(caplog):
    """One WARNING when the episode first reaches the cap; silence on every later cap retry."""
    runner = _make_runner()
    runner._update_platform_runtime_status = Mock()
    info = _queue_entry(runner)

    backs = _bump_to_cap(runner, info, caplog)

    assert backs[-1] == _RECONNECT_BACKOFF_CAP
    announced = _cap_lines(caplog)
    assert len(announced) == 1, (
        "the cap announcement must fire exactly once per failing episode, not per retry: "
        + "\n".join(r.getMessage() for r in _cap_lines(caplog))
    )
    assert announced[0].levelno == logging.WARNING, "the cadence went quiet: this must be loud"
    assert info["cap_announced"] is True


@pytest.mark.asyncio
async def test_reconnect_announces_recovery_and_rearms_the_announcement(caplog, monkeypatch):
    """A successful reconnect logs the recovery line, drops the queue entry (which carries
    cap_announced away with it), and a NEW failing episode announces at the cap again."""
    runner = _make_runner()
    runner._update_platform_runtime_status = Mock()
    runner._sync_voice_mode_state_to_adapter = Mock()
    runner._bind_voice_input_callback = Mock()
    runner._schedule_restart_notice_replay = Mock()
    runner._redeliver_failed_obligations_for_platform = AsyncMock()
    runner._schedule_resume_pending_sessions = Mock()
    monkeypatch.setattr("gateway.channel_directory.build_channel_directory", AsyncMock())

    with caplog.at_level(logging.INFO):  # the recovery line is INFO; capture it too
        # Episode 1: fail up to the cap -- one announcement.
        info = _queue_entry(runner)
        runner._failed_platforms[Platform.TELEGRAM] = info
        _bump_to_cap(runner, info, caplog)
        assert len(_cap_lines(caplog)) == 1

        # The watcher's success path, for real: publishes the adapter, pops the queue entry, announces.
        adapter = StubAdapter(succeed=True)
        await runner._install_reconnected_adapter(Platform.TELEGRAM, adapter)

        recovered = [r.getMessage() for r in caplog.records if RECOVERY_LINE in r.getMessage()]
        assert len(recovered) == 1, "the warning promises 'recovery will be announced' — it must be"
        assert Platform.TELEGRAM not in runner._failed_platforms, "the queue entry (and its flag) must be gone"

        # Episode 2: the same platform fails again -- the fresh entry carries no cap_announced,
        # so reaching the cap announces again rather than silently re-using episode 1's flag.
        runner._failed_platforms[Platform.TELEGRAM] = _queue_entry(runner)
        _bump_to_cap(runner, runner._failed_platforms[Platform.TELEGRAM], caplog)
        assert len(_cap_lines(caplog)) == 2, "a new failing episode must be able to announce"
