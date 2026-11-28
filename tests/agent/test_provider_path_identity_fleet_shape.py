"""Path identity on the real fleet shape (reviewer finding #1, 2026-11-20).

Every profile on this fleet dials ``provider: gpud``, and gpud is a relay that multiplexes several
upstreams off one address. A probe of the live endpoint (2026-11-20) shows exactly that:

    claude-sub/opus-5.5              owned_by=claude-subscription   <- the Claude subscription
    deepseek/deepseek-v4.1-flash     owned_by=openrouter            <- OpenRouter-routed
    qfn-nvfp4-w4a8                   owned_by=strata                <- served on this box
    swift-27b                        owned_by=llamacpp              <- served on this box

Keying a lock on the provider name would close every local model on the box when one Claude
account hits its spend cap — a wider outage than the storm the lock exists to stop. These tests
pin the rule that fixes it: on a local endpoint the model's namespace is the route; a model with
no namespace is local and never takes a lock; on a public endpoint the provider is the route.
"""

import httpx
import openai
import pytest

from agent.error_classifier import classify_api_error
from agent.provider_locks import (
    canonical_provider, create_lock, dial, egress_path, maybe_lock_from_error, model_namespace,
)

# The live relay and a public reseller, as the fleet actually spells them.
RELAY = "http://192.168.1.97:8080/v1"
OPENROUTER = "https://openrouter.ai/api/v1"


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    return hermes_home


def _status_error(status, body):
    request = httpx.Request("POST", f"{RELAY}/chat/completions")
    response = httpx.Response(status, json=body, request=request)
    message = body.get("message") or "refused"
    return openai.APIStatusError(message, response=response, body=body)


# ── the rule, as a pure function ────────────────────────────────────────────

def test_alias_spellings_are_one_provider():
    """``custom:gpud`` (auxiliary block) and ``gpud`` (main block) are the same relay."""
    assert canonical_provider("custom:gpud") == canonical_provider("gpud") == "gpud"


def test_namespace_extraction():
    assert model_namespace("claude-sub/opus-5.5") == "claude-sub"
    assert model_namespace("qfn-nvfp4-w4a8") == ""


@pytest.mark.parametrize(("provider", "model", "base_url", "expected"), [
    # Relay: the namespace is the route; the provider name is only the address.
    ("gpud", "claude-sub/opus-5.5", RELAY, "claude-sub"),
    ("custom:gpud", "claude-sub/opus-5.5", RELAY, "claude-sub"),
    ("custom:gpud", "deepseek/deepseek-v4.1-flash", RELAY, "deepseek"),
    ("gpud", "qfn-nvfp4-w4a8", RELAY, ""),          # local model: no lockable path
    # Public reseller: the provider IS the egress; its vendor prefixes are catalog labels.
    ("openrouter", "anthropic/claude-haiku-4.5", OPENROUTER, "openrouter"),
    ("openrouter", "deepseek/deepseek-v4.1-flash", OPENROUTER, "openrouter"),
])
def test_route_resolves_to_the_path_the_traffic_exits_through(provider, model, base_url, expected):
    assert egress_path(provider, model, base_url) == expected


# ── the reviewer's reproduction, inverted: what must happen instead ─────────

def test_claude_sub_spend_cap_locks_claude_sub_not_the_whole_relay(home):
    """provider=gpud + model=claude-sub/opus-5.5 + billing -> claude-sub.lock, never gpud.lock."""
    body = {"status": 429, "message": "You have reached your monthly spend limit for this plan."}
    classified = classify_api_error(_status_error(502, body), provider="gpud",
                                    model="claude-sub/opus-5.5", base_url=RELAY)
    lock = maybe_lock_from_error(classified, provider="gpud", component="agent-loop",
                                 model="claude-sub/opus-5.5", base_url=RELAY)
    assert lock is not None and lock.lock_class == "billing"
    assert lock.path == "claude-sub"
    assert (home / "providers" / "claude-sub.lock").exists()
    assert not (home / "providers" / "gpud.lock").exists(), "the relay itself must not be locked"


def test_local_models_keep_dialing_while_claude_sub_is_locked(home):
    """The whole point: a dead Claude account must not cut the box's own inference."""
    create_lock(provider="claude-sub", lock_class="billing", reason="monthly spend limit")
    for local in ("qfn-nvfp4-w4a8", "swift-27b", "sabi-noema-nvfp4"):
        dial(provider="gpud", model=local, base_url=RELAY, component="test")  # must not raise


def test_a_fallback_on_the_same_locked_path_is_refused_too(home):
    """Correct by construction: the next rung on claude-sub meets the same check on its own dial."""
    create_lock(provider="claude-sub", lock_class="billing", reason="monthly spend limit")
    with pytest.raises(Exception) as excinfo:
        dial(provider="gpud", model="claude-sub/sonnet-5.5", base_url=RELAY, component="test")
    assert excinfo.value.lock.path == "claude-sub"


def test_both_alias_spellings_refuse_the_same_lock(home):
    """One relay, two config spellings, one lock — otherwise the other spelling keeps dialing."""
    create_lock(provider="claude-sub", lock_class="billing", reason="monthly spend limit")
    for spelling in ("gpud", "custom:gpud", "GPUD", "custom:GPUD"):
        with pytest.raises(Exception):
            dial(provider=spelling, model="claude-sub/opus-5.5", base_url=RELAY, component="test")


def test_openrouter_locks_once_not_once_per_vendor(home):
    """A dead OpenRouter is one closed path, not one per model vendor in its catalog."""
    classified = classify_api_error(
        _status_error(429, {"error": {"message": "No usable credits on this OpenRouter account"}}),
        provider="openrouter", model="anthropic/claude-haiku-4.5", base_url=OPENROUTER)
    lock = maybe_lock_from_error(classified, provider="openrouter", component="agent-loop",
                                 model="anthropic/claude-haiku-4.5", base_url=OPENROUTER)
    assert lock is not None and lock.path == "openrouter"
    assert not (home / "providers" / "anthropic.lock").exists()
