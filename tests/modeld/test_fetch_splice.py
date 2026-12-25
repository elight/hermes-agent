"""Leg-3 splice tests (card t_b1f635f3): hermes_cli.models.fetch_api_models.

The picker's model-list primitive must consult the warm modeld first and
fall back to the direct probe on ANY daemon miss. Byte-for-byte row parity
is the contract: the same upstream bytes must yield the same model-id list
whether they arrived from the daemon or from the provider directly (both
paths run the same payload parser).
"""

import json

import pytest

from modeld import client
from hermes_cli import models

from tests.modeld.test_client import StubDaemon

BASE = "http://127.0.0.1:9/v1"
PAYLOAD = {"object": "list", "data": [
    {"id": "alpha-model", "created": 1796000000, "owned_by": "mock"},
    {"id": "beta-model", "created": 1796000001, "owned_by": "mock"},
    {"created": 1796000002},  # no id -> "" like the direct parser yields
]}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    client.reset_state_for_tests()
    monkeypatch.delenv(client.URL_ENV, raising=False)
    monkeypatch.delenv(client.DISABLE_ENV, raising=False)
    import hermes_cli.config

    monkeypatch.setattr(hermes_cli.config, "load_config_readonly", dict)
    yield
    client.reset_state_for_tests()


@pytest.fixture()
def stub():
    s = StubDaemon(body=json.dumps(PAYLOAD).encode())
    yield s
    s.stop()


def _serve(stub):
    stub.serves = [{"slug": "gpud", "base_url": BASE, "etag": stub.etag,
                    "last_updated": "2026-12-07T14:00:00Z", "age_s": 1.0,
                    "upstream_ok": True}]


class DirectProbeRecorder:
    """Stands in for probe_api_models; records calls, replays a canned result."""

    def __init__(self, models=None):
        self.calls = []
        self.models = [] if models is None else models

    def __call__(self, api_key, base_url, timeout=5.0, api_mode=None,
                 request_headers=None):
        self.calls.append(base_url)
        return {"models": self.models, "probed_url": base_url.rstrip("/") + "/models",
                "resolved_base_url": base_url.rstrip("/"),
                "suggested_base_url": None, "used_fallback": False}


# ─── daemon preferred when it serves our URL ────────────────────────────

def test_daemon_serving_url_skips_direct_probe(stub, monkeypatch):
    _serve(stub)
    monkeypatch.setenv(client.URL_ENV, stub.url)
    direct = DirectProbeRecorder(models=["SHOULD-NOT-BE-USED"])
    monkeypatch.setattr(models, "probe_api_models", direct)
    got = models.fetch_api_models(None, BASE)
    assert got == ["alpha-model", "beta-model", ""]
    assert direct.calls == []
    assert len(stub.model_reads) == 1


def test_daemon_absent_direct_probe_byte_identical(stub, monkeypatch):
    # stub serves nothing -> client returns None -> direct path answers alone.
    monkeypatch.setenv(client.URL_ENV, stub.url)
    direct = DirectProbeRecorder(models=["alpha-model", "beta-model", ""])
    monkeypatch.setattr(models, "probe_api_models", direct)
    got = models.fetch_api_models(None, BASE)
    assert got == ["alpha-model", "beta-model", ""]
    assert direct.calls == [BASE]
    assert stub.model_reads == []


def test_unserved_url_goes_direct(stub, monkeypatch):
    _serve(stub)
    monkeypatch.setenv(client.URL_ENV, stub.url)
    direct = DirectProbeRecorder(models=["direct-only"])
    monkeypatch.setattr(models, "probe_api_models", direct)
    other = "http://127.0.0.1:9999/v1"
    assert models.fetch_api_models(None, other) == ["direct-only"]
    assert direct.calls == [other]


def test_kill_switch_env_forces_direct(stub, monkeypatch):
    _serve(stub)
    monkeypatch.setenv(client.URL_ENV, stub.url)
    monkeypatch.setenv(client.DISABLE_ENV, "1")
    direct = DirectProbeRecorder(models=["direct-only"])
    monkeypatch.setattr(models, "probe_api_models", direct)
    assert models.fetch_api_models(None, BASE) == ["direct-only"]
    assert stub.health_hits == 0


# ─── row parity: same bytes, same ids, daemon vs direct ─────────────────

def test_row_parity_daemon_vs_direct(monkeypatch):
    """Both paths must parse with the SAME code (no client-side re-parse)."""
    import hermes_cli.chat_catalog

    monkeypatch.setattr(hermes_cli.chat_catalog, "note_catalog_item", lambda item: False)
    body = json.dumps(PAYLOAD).encode()

    def fake_get_json(url, timeout=5.0, headers=None, **kw):
        return PAYLOAD

    monkeypatch.setattr(models, "_get_json", fake_get_json)
    direct_ids = models.fetch_api_models(None, BASE)

    class ParityDaemon:
        pass

    stub = StubDaemon(body=body)
    try:
        stub.serves = [{"slug": "gpud", "base_url": BASE, "etag": stub.etag,
                        "last_updated": "2026-12-07T14:00:00Z", "age_s": 1.0,
                        "upstream_ok": True}]
        monkeypatch.setenv(client.URL_ENV, stub.url)
        daemon_ids = models.fetch_api_models(None, BASE)
    finally:
        stub.stop()
    assert daemon_ids == direct_ids
    assert daemon_ids == ["alpha-model", "beta-model", ""]


def test_empty_catalog_parity(stub, monkeypatch):
    """An empty-but-real catalog is [] on both paths (not None)."""
    stub.body = json.dumps({"object": "list", "data": []}).encode()
    _serve(stub)
    monkeypatch.setenv(client.URL_ENV, stub.url)
    direct = DirectProbeRecorder(models=[])
    monkeypatch.setattr(models, "probe_api_models", direct)
    assert models.fetch_api_models(None, BASE) == []
    assert direct.calls == []  # daemon answered; empty list is authoritative


# ─── daemon weirdness must never break the picker ───────────────────────

def test_garbage_daemon_body_falls_back_direct(stub, monkeypatch):
    _serve(stub)
    stub.body = b"<html>not json</html>"
    monkeypatch.setenv(client.URL_ENV, stub.url)
    direct = DirectProbeRecorder(models=["direct-only"])
    monkeypatch.setattr(models, "probe_api_models", direct)
    assert models.fetch_api_models(None, BASE) == ["direct-only"]
    assert direct.calls == [BASE]


def test_non_object_json_body_falls_back_direct(stub, monkeypatch):
    _serve(stub)
    stub.body = b"[1, 2, 3]"
    monkeypatch.setenv(client.URL_ENV, stub.url)
    direct = DirectProbeRecorder(models=["direct-only"])
    monkeypatch.setattr(models, "probe_api_models", direct)
    assert models.fetch_api_models(None, BASE) == ["direct-only"]


def test_dead_daemon_mid_session_falls_back(stub, monkeypatch):
    """Daemon dies after serving once; direct path takes over, no exception."""
    _serve(stub)
    monkeypatch.setenv(client.URL_ENV, stub.url)
    direct = DirectProbeRecorder(models=["direct-only"])
    monkeypatch.setattr(models, "probe_api_models", direct)
    assert models.fetch_api_models(None, BASE) == ["alpha-model", "beta-model", ""]
    stub.stop()
    client.reset_state_for_tests()
    assert models.fetch_api_models(None, BASE) == ["direct-only"]


# ─── refresh semantics (leg-3 addition) ─────────────────────────────────
# An explicit picker refresh must RE-READ the daemon: skip the <=2s reuse
# window and send no stored validator. A normal open inside the window
# answers from cache with zero HTTP.

def test_force_read_skips_reuse_window_and_sends_no_validator(stub, monkeypatch):
    monkeypatch.setattr(client, "_REUSE_TTL_OVERRIDE", 60.0)  # reuse window wider than the test
    _serve(stub)
    monkeypatch.setenv(client.URL_ENV, stub.url)
    direct = DirectProbeRecorder(models=["SHOULD-NOT-BE-USED"])
    monkeypatch.setattr(models, "probe_api_models", direct)
    expected = ["alpha-model", "beta-model", ""]
    assert models.fetch_api_models(None, BASE) == expected
    assert models.fetch_api_models(None, BASE) == expected   # reuse window: zero HTTP
    assert len(stub.model_reads) == 1
    with client.force_refresh():
        assert models.fetch_api_models(None, BASE) == expected
    assert len(stub.model_reads) == 2
    assert direct.calls == []
    # Neither the cache-fill nor the forced re-read replays a validator.
    assert all(read.get("if-none-match") is None for read in stub.model_reads)


def test_refresh_context_forces_modeld_reads(stub, monkeypatch):
    monkeypatch.setattr(client, "_REUSE_TTL_OVERRIDE", 60.0)
    _serve(stub)
    monkeypatch.setenv(client.URL_ENV, stub.url)
    direct = DirectProbeRecorder(models=["SHOULD-NOT-BE-USED"])
    monkeypatch.setattr(models, "probe_api_models", direct)
    expected = ["alpha-model", "beta-model", ""]
    assert models.fetch_api_models(None, BASE) == expected
    with client.force_refresh(True):
        assert models.fetch_api_models(None, BASE) == expected
    assert len(stub.model_reads) == 2       # inside the context: re-read the daemon
    assert models.fetch_api_models(None, BASE) == expected
    assert len(stub.model_reads) == 2       # outside: reuse window again
    assert stub.model_reads[1].get("if-none-match") is None
    assert direct.calls == []


def test_picker_refresh_wires_the_force_context(monkeypatch):
    """build_model_options_payload(refresh=True) must activate modeld_force_refresh
    for the payload build; a normal open must not."""
    import contextlib

    from hermes_cli import inventory

    entered = []
    real_cm = client.force_refresh

    @contextlib.contextmanager
    def spy_cm(enabled=True):
        entered.append(bool(enabled))
        with real_cm(enabled):
            yield

    seen = {}

    def fake_payload(ctx, **kw):
        seen.update(kw)
        seen["active"] = client._force_refresh.get()  # must be True inside refresh
        return {"providers": []}

    monkeypatch.setattr(client, "force_refresh", spy_cm)
    monkeypatch.setattr(inventory, "build_models_payload", fake_payload)
    monkeypatch.setattr(inventory, "_apply_limits", lambda rows: None)
    monkeypatch.setattr(inventory, "_apply_usage", lambda rows: None)
    monkeypatch.setattr(inventory, "_prewarm_pricing_async", lambda *a, **k: None)
    ctx = inventory.ConfigContext(current_provider="custom", current_model="m",
                                  current_base_url=BASE, user_providers={}, custom_providers=[])

    inventory.build_model_options_payload(ctx, refresh=True)
    assert entered == [True]
    assert seen["active"] is True

    entered.clear()
    seen.clear()
    inventory.build_model_options_payload(ctx, refresh=False)
    assert entered == [False]
    assert seen["active"] is False
