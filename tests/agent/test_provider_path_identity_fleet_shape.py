"""Path identity on the real fleet shape (reviewer findings #1, 2026-11-20 and round 2, 2026-11-28).

Every profile on this fleet dials ``provider: gpud``, and gpud is a relay that multiplexes several
upstreams off one address. A probe of the live endpoint shows exactly that, and the relay publishes
the routing itself (``owned_by`` on ``/v1/models``):

    claude-sub/opus-5.5              owned_by=claude-subscription   <- the Claude subscription
    deepseek/deepseek-v4.1-flash     owned_by=openrouter            <- OpenRouter-routed
    qfn-nvfp4-w4a8                   owned_by=strata                <- served on this box
    swift-27b                        owned_by=llamacpp              <- served on this box

Round 1 showed what happens when the lock ignores all this: keying on the provider name closed
every local model on the box when one Claude account hit its spend cap. Round 2 showed the twin:
keying on the model namespace closed ``deepseek`` when the account that actually died was
OpenRouter's, leaving every other OpenRouter-routed model hammering the same dead credit (reviewer
reproduction: a real 402 "add more credits", and ``hermes providers --reopen openrouter`` found
nothing). These tests pin the rule that fixes both: on a relay the relay's own catalog says which
account a model exits through — the namespace only names the path when it IS the owner spelled
short (claude-sub ⊏ claude-subscription). A model with no namespace is local and never takes a
lock. On a public endpoint the provider is the route.
"""

import httpx
import openai
import pytest

from agent import provider_locks
from agent.error_classifier import classify_api_error
from agent.provider_locks import (
    canonical_provider, clear_lock, create_lock, dial, egress_path, maybe_lock_from_error,
    model_namespace,
)

# The live relay and a public reseller, as the fleet actually spells them.
RELAY = "http://192.168.1.97:8080/v1"
OPENROUTER = "https://openrouter.ai/api/v1"

# The fleet's relay catalog, pinned from the live probe of 192.168.1.97 plus the two models named
# in the round-2 review reproduction. The catalog rotates with operator config; what these tests
# pin is the SHAPE — owner-equals-namespace, owner-names-another-account, no namespace — not the
# inventory of a given evening.
FLEET_CATALOG = {
    "claude-sub/fable-5.2": "claude-subscription",
    "claude-sub/haiku-5.5": "claude-subscription",
    "claude-sub/mythos-5.2": "claude-subscription",
    "claude-sub/opus-5.5": "claude-subscription",
    "claude-sub/sonnet-5.5": "claude-subscription",
    "deepseek/deepseek-v4.1-flash": "openrouter",
    "google/gemini-3-flash": "openrouter",
    "anthropic/claude-haiku-4.5": "openrouter",
    "qfn-nvfp4-w4a8": "strata",
    "sabi-noema-nvfp4": "vllm",
    "swift-27b": "llamacpp",
    "swift-max-27b": "llamacpp",
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    return hermes_home


@pytest.fixture(autouse=True)
def pinned_relay_catalog(monkeypatch):
    """The dial and trip sides ask the relay where each model exits; pin that answer.

    Tests must not reach the live fleet's catalog: it changes with operator config, and a test
    suite that depends on a running relay is not a test suite. One test opts out explicitly to
    pin the behaviour when the relay CANNOT be read."""
    monkeypatch.setattr(provider_locks, "relay_catalog", lambda base_url: dict(FLEET_CATALOG))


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
    # Relay + catalog: the owner is the path, unless the namespace already names the owner.
    ("gpud", "claude-sub/opus-5.5", RELAY, "claude-sub"),
    ("custom:gpud", "claude-sub/opus-5.5", RELAY, "claude-sub"),
    # Round-2 finding: the vendor prefix is a catalog label. OpenRouter-routed means the traffic
    # exits through OpenRouter's account, whatever the model's own namespace says.
    ("custom:gpud", "deepseek/deepseek-v4.1-flash", RELAY, "openrouter"),
    ("gpud", "google/gemini-3-flash", RELAY, "openrouter"),
    ("custom:gpud", "anthropic/claude-haiku-4.5", RELAY, "openrouter"),
    ("gpud", "qfn-nvfp4-w4a8", RELAY, ""),          # local model: no lockable path
    # Public reseller: the provider IS the egress; its vendor prefixes are catalog labels.
    ("openrouter", "anthropic/claude-haiku-4.5", OPENROUTER, "openrouter"),
    ("openrouter", "deepseek/deepseek-v4.1-flash", OPENROUTER, "openrouter"),
])
def test_route_resolves_to_the_path_the_traffic_exits_through(provider, model, base_url, expected):
    assert egress_path(provider, model, base_url, owned_by=FLEET_CATALOG) == expected


def test_unknown_relay_model_falls_back_to_its_namespace():
    """A model the catalog doesn't list is still routed by its namespace — best fact left."""
    assert egress_path("gpud", "newvendor/new-model-7", RELAY, owned_by=FLEET_CATALOG) == "newvendor"


def test_no_base_url_still_never_locks_the_relay_name(home):
    """Reviewer note (round 2): an agent whose base_url came through empty must not recreate the
    round-1 outage by falling back to the provider name — the model's namespace still names the
    route; only a model with no namespace has nothing better than the provider."""
    assert egress_path("gpud", "claude-sub/opus-5.5", "") == "claude-sub"
    assert egress_path("gpud", "qfn-nvfp4-w4a8", "") == "gpud"  # nothing routes it but the name
    # ...and the trip side agrees: a spend-cap reply with an empty base_url closes claude-sub.
    body = {"status": 429, "message": "You have reached your monthly spend limit for this plan."}
    request = httpx.Request("POST", "http://192.168.1.97:8080/v1/chat/completions")
    response = httpx.Response(502, json=body, request=request)
    err = openai.APIStatusError(body["message"], response=response, body=body)
    classified = classify_api_error(err, provider="gpud", model="claude-sub/opus-5.5", base_url="")
    lock = maybe_lock_from_error(classified, provider="gpud", component="agent-loop",
                                 model="claude-sub/opus-5.5", base_url="")
    assert lock is not None and lock.path == "claude-sub"
    assert not (home / "providers" / "gpud.lock").exists()


def test_unreadable_relay_falls_back_to_its_namespace(home, monkeypatch):
    """A relay that can't answer must not stall or misroute the lock — namespace is the fallback."""
    monkeypatch.setattr(provider_locks, "relay_catalog", lambda base_url: {})
    body = {"message": "Prompt tokens limit exceeded for your plan tier, please add more credits"}
    classified = classify_api_error(_status_error(402, body), provider="gpud",
                                    model="deepseek/deepseek-v4.1-flash", base_url=RELAY)
    lock = maybe_lock_from_error(classified, provider="gpud", component="agent-loop",
                                 model="deepseek/deepseek-v4.1-flash", base_url=RELAY)
    assert lock is not None and lock.path == "deepseek"


# ── the reviewer's reproductions, inverted: what must happen instead ─────────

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


def test_openrouter_credit_death_through_the_relay_locks_openrouter(home):
    """Round-2 reproduction: the real 402 arrived on a deepseek model; the dead path is openrouter."""
    body = {"message": "Prompt tokens limit exceeded for your plan tier, please add more credits"}
    classified = classify_api_error(_status_error(402, body), provider="custom:gpud",
                                    model="deepseek/deepseek-v4.1-flash", base_url=RELAY)
    lock = maybe_lock_from_error(classified, provider="custom:gpud", component="agent-loop",
                                 model="deepseek/deepseek-v4.1-flash", base_url=RELAY)
    assert lock is not None and lock.lock_class == "billing"
    assert lock.path == "openrouter"
    assert (home / "providers" / "openrouter.lock").exists()
    assert not (home / "providers" / "deepseek.lock").exists(), \
        "the vendor namespace is a catalog label, not the account that died"


def test_a_second_openrouter_model_through_the_relay_is_refused(home):
    """The whole point of the fix: any other OpenRouter-routed model meets the same lock."""
    body = {"message": "Prompt tokens limit exceeded for your plan tier, please add more credits"}
    classified = classify_api_error(_status_error(402, body), provider="custom:gpud",
                                    model="deepseek/deepseek-v4.1-flash", base_url=RELAY)
    maybe_lock_from_error(classified, provider="custom:gpud", component="agent-loop",
                          model="deepseek/deepseek-v4.1-flash", base_url=RELAY)
    for other in ("google/gemini-3-flash", "anthropic/claude-haiku-4.5"):
        with pytest.raises(provider_locks.ProviderPathLocked) as excinfo:
            dial(provider="custom:gpud", model=other, base_url=RELAY, component="test")
        assert excinfo.value.lock.path == "openrouter"
    # and the operator can actually clear what the fleet closed:
    assert clear_lock("openrouter") is True
    dial(provider="custom:gpud", model="google/gemini-3-flash", base_url=RELAY, component="test")


def test_openrouter_lock_leaves_claude_sub_and_local_models_open(home):
    """One dead OpenRouter account closes one path; the rest of the fleet keeps serving."""
    create_lock(provider="openrouter", lock_class="billing", reason="no credits")
    dial(provider="gpud", model="claude-sub/opus-5.5", base_url=RELAY, component="test")
    for local in ("qfn-nvfp4-w4a8", "swift-27b", "sabi-noema-nvfp4"):
        dial(provider="gpud", model=local, base_url=RELAY, component="test")  # must not raise


def test_local_models_keep_dialing_while_claude_sub_is_locked(home):
    """The whole point of round 1: a dead Claude account must not cut the box's own inference."""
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
