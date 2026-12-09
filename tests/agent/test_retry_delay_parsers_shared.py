"""Invariants for the shared retry-delay parsers in ``agent/retry_utils.py``.

Cluster: every consumer of ``Retry-After`` / free-text reset grammars goes through one parser,
so an HTTP-date header or a "resets in 2 hours 5 minutes" body yields the same wait everywhere.
"""

from datetime import datetime, timedelta, timezone, UTC
from email.utils import format_datetime
from types import SimpleNamespace

import pytest

from agent.retry_utils import parse_retry_after_seconds, reset_delay_from_message


def _http_date(seconds_ahead: int) -> str:
    return format_datetime(datetime.now(UTC) + timedelta(seconds=seconds_ahead), usegmt=True)


class TestRetryAfterHeaderOneParser:
    def test_http_date_header_parsed_identically_at_formerly_divergent_sites(self):
        """The error-context extractor and nous_rate_guard used to float() the header and silently
        drop the RFC 7231 date form; both must now agree with the canonical."""
        from agent.agent_runtime_helpers import extract_api_error_context
        from agent.nous_rate_guard import _parse_reset_seconds
        import time

        header = _http_date(90)
        canonical = parse_retry_after_seconds(header)
        assert 85 <= canonical <= 90

        guard = _parse_reset_seconds({"Retry-After": header})
        assert guard is not None and abs(guard - canonical) < 2

        err = Exception("rate limited")
        err.response = SimpleNamespace(headers={"Retry-After": header})
        ctx = extract_api_error_context(err)
        assert 85 <= ctx["reset_at"] - time.time() <= 91

    def test_metrics_sender_clamps_on_top_of_the_shared_parser(self):
        from hermes_cli.observability.shared_metrics_sender import _retry_after_seconds

        assert _retry_after_seconds(_http_date(120), 7) in (119, 120)
        assert _retry_after_seconds("0", 7) == 1          # floor survives
        assert _retry_after_seconds("99999999", 7) == 86_400  # cap survives
        assert _retry_after_seconds("garbage", 7) == 7


class TestResetDelayOneTable:
    @pytest.mark.parametrize("message, seconds", [
        ("Weekly usage limit reached. Resets in 6hr 29min.", 6 * 3600 + 29 * 60),
        ("resets in 2 hours 5 minutes", 2 * 3600 + 5 * 60),
        ("Limit hit; resets in 45s", 45.0),
        ('"quotaResetDelay": "1500ms"', 1.5),
        ("please retry after 12 seconds", 12.0),
        # Both grammars in one body: the explicit retry-after wins (pool precedence), not the
        # multi-hour quota window.
        ("Rate limited. Retry after 30s; resets in 4hr", 30.0),
    ])
    def test_credential_pool_and_error_context_agree(self, message, seconds):
        """The pooled-credential cooldown and the UI's error context read the same table, so the
        long-form "hours/minutes" grammar (which the pool used to miss) resolves at both sites."""
        import time
        from agent.credential_pool import _normalize_error_context

        assert reset_delay_from_message(message) == pytest.approx(seconds)
        normalized = _normalize_error_context({"message": message})
        assert normalized["reset_at"] - time.time() == pytest.approx(seconds, abs=2)

    def test_no_grammar_means_no_reset(self):
        from agent.credential_pool import _normalize_error_context

        assert reset_delay_from_message("resets in the future, maybe") is None
        assert "reset_at" not in _normalize_error_context({"message": "resets in the future, maybe"})


class TestClockFormReset:
    """The Anthropic plan-window line names the wall clock when the window reopens, in the
    account's IANA zone — "resets 5:50am (America/New_York)" — instead of a duration (the
    2026-11-17/2026-12-02 claude-sub storm body; verbatim rows in
    ``test_error_classifier_observed.py``). Wall-time semantics come from zoneinfo: next
    occurrence, DST-gap hours resolved to real instants, an unknown zone meaning no reset.
    """

    # Verbatim from principal-engineer errors.log, 2026-12-02 16:59:06.
    WALL_CLOCK_LINE = "You've hit your 5-hour limit · resets 12:10pm (America/New_York)"

    @staticmethod
    def _next_occurrence(hour, minute, zone_name, now):
        from zoneinfo import ZoneInfo

        zone = ZoneInfo(zone_name)
        day = now.astimezone(zone).date()
        for _ in range(4):
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            if candidate > now:
                return (candidate - now).total_seconds()
            day += timedelta(days=1)
        raise AssertionError("no next occurrence inside the probe horizon")

    def test_live_line_delays_until_the_named_wall_clock_next_occurs(self):
        expected = self._next_occurrence(12, 10, "America/New_York", datetime.now(UTC))
        assert reset_delay_from_message(self.WALL_CLOCK_LINE) == pytest.approx(expected, abs=5)

    def test_clock_form_feeds_the_pool_cooldown(self):
        import time
        from agent.credential_pool import _normalize_error_context

        expected = self._next_occurrence(12, 10, "America/New_York", datetime.now(UTC))
        normalized = _normalize_error_context({"message": self.WALL_CLOCK_LINE})
        assert normalized["reset_at"] - time.time() == pytest.approx(expected, abs=5)

    def test_day_rollover_waits_until_tomorrow(self):
        from agent.retry_utils import RESET_CLOCK_RE, _clock_reset_seconds

        # 2026-12-03 12:00Z is 07:00 in New York: 5:50am has passed, so the wait runs to
        # tomorrow's occurrence, 05:50 EST = 10:50Z — 22h50m.
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
        m = RESET_CLOCK_RE.search("your 5-hour limit resets 5:50am (America/New_York)")
        assert m and _clock_reset_seconds(m, now=now) == 22 * 3600 + 50 * 60

    def test_spring_forward_gap_resolves_to_the_post_shift_instant(self):
        from zoneinfo import ZoneInfo
        from agent.retry_utils import RESET_CLOCK_RE, _clock_reset_seconds

        # 2026-03-08 in the US: clocks jump 02:00 EST -> 03:00 EDT, so that 2:30am never
        # exists. now is after March 7's own 2:30am, so the gap day is the next candidate.
        now = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)  # Saturday 07:00 EST
        m = RESET_CLOCK_RE.search("resets 2:30am (America/New_York)")
        assert m
        after_shift = datetime(2026, 3, 8, 3, 30, tzinfo=ZoneInfo("America/New_York"))
        assert _clock_reset_seconds(m, now=now) == (after_shift - now).total_seconds()

    def test_fall_back_repeated_hour_takes_the_first_occurrence(self):
        from zoneinfo import ZoneInfo
        from agent.retry_utils import RESET_CLOCK_RE, _clock_reset_seconds

        # 2026-11-01 in the US: 1:30am arrives twice (EDT, then EST again); the earlier
        # occurrence is the wait — a breaker may open late, never early into a closed window.
        now = datetime(2026, 11, 1, 4, 0, tzinfo=UTC)  # midnight in New York, still EDT
        m = RESET_CLOCK_RE.search("resets 1:30am (America/New_York)")
        assert m
        first = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=0)
        assert _clock_reset_seconds(m, now=now) == (first - now).total_seconds()

    def test_a_zone_that_does_not_exist_is_no_reset(self):
        from agent.retry_utils import RESET_CLOCK_RE, _clock_reset_seconds

        m = RESET_CLOCK_RE.search("resets 5:50am (Mars/Olympus_Mons)")
        assert m and _clock_reset_seconds(m, now=datetime.now(UTC)) is None

    def test_lowercased_zone_recovers_because_the_classifier_lowercases_the_message(self):
        from agent.retry_utils import RESET_CLOCK_RE, _clock_reset_seconds

        # ``_build_error_msg`` lowercases everything before the grammar sees it, so
        # "america/new_york" must resolve like "America/New_York".
        now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
        m = RESET_CLOCK_RE.search("you've hit your 5-hour limit · resets 5:50am (america/new_york)")
        assert m and _clock_reset_seconds(m, now=now) == 22 * 3600 + 50 * 60

    def test_bogus_clock_values_are_no_reset(self):
        from agent.retry_utils import RESET_CLOCK_RE, _clock_reset_seconds

        for text in ("resets 13:00pm (America/New_York)", "resets 5:70am (America/New_York)"):
            m = RESET_CLOCK_RE.search(text)
            assert m and _clock_reset_seconds(m, now=datetime.now(UTC)) is None

    def test_explicit_duration_outranks_the_wall_clock(self):
        # Same precedence as "Retry after 30s; resets in 4hr": the short explicit wait is the
        # one the provider asks for; the clock only names the surrounding window.
        assert reset_delay_from_message(
            "Rate limited. Retry after 30s; your 5-hour limit resets 5:50am (America/New_York)"
        ) == 30.0

    def test_verb_forms_at_and_plain_reset_are_accepted(self):
        # Canonical IANA zone: the minimal tzdata build on some hosts ships only those
        # (US/Eastern is missing here), and providers emit canonical names anyway.
        expected = self._next_occurrence(12, 10, "America/New_York", datetime.now(UTC))
        assert reset_delay_from_message(
            "usage limit; reset at 12:10pm (America/New_York)") == pytest.approx(expected, abs=5)
