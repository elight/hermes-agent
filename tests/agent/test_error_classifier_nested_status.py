"""A 429 wrapped in a 502 is still a 429 — unwrap before classifying (#91091, #80553).

claude-sub relays its upstream's refusal inside an HTTP 502 envelope. Classifying the envelope
made a hard monthly quota read as a transient server error, so every session retried the same
dead account for an hour (2026-11-20). The nested status is the real verdict; the envelope only
says a relay carried it.
"""

import time

import httpx
import openai
import pytest

from agent.error_classifier import FailoverReason, classify_api_error
from agent.provider_locks import ProviderLock, ProviderPathLocked

RELAY = "https://claude-sub.example.test/v1"
MODEL = "claude-opus-5-5"


def _error(status, body):
    request = httpx.Request("POST", f"{RELAY}/chat/completions")
    response = httpx.Response(status, json=body, request=request)
    message = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else None
    message = message or body.get("message") or "refused"
    if status == 429:
        return openai.RateLimitError(message, response=response, body=body)
    return openai.APIStatusError(message, response=response, body=body)


def _classify(error):
    return classify_api_error(error, provider="claude-sub", model=MODEL, base_url=RELAY)


def _wrapped(status, nested_status, message, **extra_error_fields):
    error = {"message": message, "code": nested_status}
    error.update(extra_error_fields)
    return _error(status, {"error": error})


# (id, nested status, message, expected reason)
UNWRAP_CASES = [
    # The 2026-11-20 failure: an exhausted monthly cap behind a 502 is billing, never a retry.
    ("monthly-usage-limit", 429, "You have reached your monthly usage limit.", FailoverReason.billing),
    ("monthly-spend-limit", 429, "Monthly spend limit reached for this account.", FailoverReason.billing),
    ("credits-exhausted", 429, "Insufficient credits: credits have been exhausted.", FailoverReason.billing),
    # A throttled 429 keeps its own class after the unwrap: backoff, not a closed path.
    ("throttled", 429, "Rate limit exceeded, please retry after 30 seconds.", FailoverReason.rate_limit),
    ("payment-required", 402, "Your account is out of funds.", FailoverReason.billing),
    ("key-refused", 401, "Invalid API key", FailoverReason.auth),
]


@pytest.mark.parametrize("case_id,nested_status,message,expected", UNWRAP_CASES,
                         ids=[c[0] for c in UNWRAP_CASES])
def test_nested_status_is_the_verdict_the_relay_carried(case_id, nested_status, message, expected):
    classified = _classify(_wrapped(502, nested_status, message))
    assert classified.reason is expected, f"{case_id}: {classified.reason} / {classified.message}"


def test_the_envelope_status_is_kept_for_display():
    classified = _classify(_wrapped(502, 429, "You have reached your monthly usage limit."))
    # Reading the record later must show what the relay answered as well as what it meant.
    assert classified.error_context.get("wrapped_status") == 502


def test_a_nested_status_never_invents_a_refusal_from_a_plain_bad_gateway():
    classified = _classify(_error(502, {"error": {"message": "Bad gateway: upstream connection reset"}}))
    assert classified.reason is FailoverReason.server_error


def test_a_nested_server_status_does_not_replace_the_envelope():
    # 5xx-in-5xx says nothing about an account; the outer status keeps its own retry story.
    classified = _classify(_wrapped(500, 503, "Upstream temporarily unavailable"))
    assert classified.status_code == 500
    assert classified.reason in {FailoverReason.server_error, FailoverReason.overloaded}


def test_an_unwrapped_429_is_unchanged():
    classified = _classify(_error(429, {"error": {"message": "Insufficient credits", "code": "insufficient_credits"}}))
    assert classified.reason is FailoverReason.billing


def test_a_502_with_no_nested_status_keeps_the_gateway_verdict():
    # v1 unwraps statuses, not prose: billing wording inside a 5xx envelope is deliberately NOT
    # re-read here, so a gateway page that mentions someone's quota cannot close a healthy path.
    classified = _classify(_error(502, {"error": {"message": "upstream rejected: insufficient_quota"}}))
    assert classified.reason is FailoverReason.server_error


# ── a lock reads as the unavailability it is, so the fallback chain walks on ──

def test_a_locked_path_classifies_as_provider_unavailability_that_falls_back():
    lock = ProviderLock(path="claude-sub", lock_class="billing", reason="monthly spend limit",
                        source="", locked_at=1_700_000_000.0, component="agent-loop", expires_at=None)
    classified = _classify(ProviderPathLocked(lock))
    assert classified.reason is FailoverReason.provider_path_locked
    # Never retried, always handed to the next rung: this is what stops the retry storm.
    assert classified.retryable is False
    assert classified.should_fallback is True
    assert classified.should_rotate_credential is False
    assert classified.error_context["locked_path"] == "claude-sub"


# ── prose envelopes: a relay that could not parse upstream names the status in prose ──
#
# The claude-sub storm bodies of 2026-11-17 / 2026-12-02 (verbatim in
# test_error_classifier_observed.py): the relay could not read upstream's answer, so the
# refusal rode inside prose — "first upstream attempt: status 429," — and the plan window
# sat in the same sentence. A named number is weaker evidence than a structured field, so
# the prose unwrap only fires when a quota-window signature corroborates it. A plain
# gateway page quoting someone else's quota still cannot close a healthy path.

_FIVE_HOUR_WALL = (
    "Incomplete upstream response (first upstream attempt: status 429, capture incomplete, "
    "native retries denied: 0, upstream said: This request would exceed your account's rate "
    "limit. Please try again later.): You've hit your 5-hour limit · resets 12:10pm "
    "(America/New_York)"
)
_MONTHLY_WALL = (
    "Incomplete upstream response (first upstream attempt: status 429, capture incomplete, "
    "native retries denied: 0, upstream said: This request would exceed your account's rate "
    "limit. Please try again later.): You've hit your monthly spend limit · raise it at "
    "https://claude.ai/settings/usage?from=cc_cli_limit_message · your 5-hour limit resets "
    "3:20am (America/New_York)"
)


def _relay_prose(inner_message: str):
    return _error(502, {"error": {"message": inner_message, "type": "claude_error"}})


def test_prose_named_429_with_a_plan_window_unwraps_and_names_the_reset():
    classified = _classify(_relay_prose(_FIVE_HOUR_WALL))
    assert classified.reason is FailoverReason.rate_limit
    assert classified.error_context.get("wrapped_status") == 502
    # The wall-clock line must arm a real cooldown, not just land on the right bucket.
    reset_at = classified.error_context.get("reset_at")
    assert reset_at is not None and time.time() < reset_at <= time.time() + 3 * 86400


def test_prose_named_month_wall_without_transient_wording_is_billing():
    # The prose unwrap hands off to the existing 429 semantics untouched: no transient
    # signal + a long window reads as billing, exactly as the structured body would.
    classified = _classify(_relay_prose(
        "Incomplete upstream response (first upstream attempt: status 429): "
        "You've hit your monthly usage limit."))
    assert classified.reason is FailoverReason.billing
    assert classified.error_context.get("wrapped_status") == 502


def test_prose_status_without_a_quota_window_is_still_a_plain_bad_gateway():
    classified = _classify(_relay_prose(
        "Incomplete upstream response (first upstream attempt: status 429, capture incomplete)"))
    assert classified.reason is FailoverReason.server_error
    assert "wrapped_status" not in classified.error_context


def test_prose_naming_a_5xx_status_is_no_unwrap_even_with_a_quota_window():
    # The prose rule matches only 4xx, like the structured one: 5xx-in-5xx says nothing
    # about an account.
    classified = _classify(_relay_prose(
        "Incomplete upstream response (first upstream attempt: status 503): "
        "monthly usage limit reached"))
    assert classified.reason in {FailoverReason.server_error, FailoverReason.overloaded}
