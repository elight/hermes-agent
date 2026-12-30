"""Grafana's timestamped webhook signature form, pinned to one route."""

import hashlib
import hmac
import logging
import time
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.config import PlatformConfig
from gateway.platforms._shared import WEBHOOK_REPLAY_WINDOW_SECONDS
from gateway.platforms.webhook import WebhookAdapter
from tests.waiting import async_wait_until


SECRET = "unit-test-signing-key"
BODY = (
    b'{"version":"1","groupKey":"{}:alertname:GrafanaRule","orgId":1,'
    b'"state":"firing","alerts":[{"alertname":"GrafanaRule",'
    b'"labels":{"cat":"test"},"status":"firing"}]}'
)
ROUTE = "monitoring-alert"


def _adapter(scheme: str = "grafana") -> WebhookAdapter:
    return WebhookAdapter(PlatformConfig(enabled=True, extra={
        "host": "127.0.0.1",
        "port": 0,
        "secret": SECRET,
        "routes": {ROUTE: {"prompt": "alert", "signature": scheme}},
    }))


def _mac(data: bytes) -> str:
    return hmac.new(SECRET.encode(), data, hashlib.sha256).hexdigest()


def _headers(timestamp: str, delimiter: str = ":", body: bytes = BODY) -> dict[str, str]:
    return {
        "X-Webhook-Signature-V2": _mac(timestamp.encode() + delimiter.encode() + body),
        "X-Webhook-Timestamp": timestamp,
    }


def _validate(adapter: WebhookAdapter, headers: dict[str, str], body: bytes = BODY) -> bool:
    request = MagicMock()
    request.headers = headers
    request.match_info = {"route_name": ROUTE}
    scheme = adapter._routes[ROUTE]["signature"]
    return adapter._validate_signature(request, body, SECRET, scheme)


def test_grafana_pin_accepts_colon_timestamp_signature():
    adapter = _adapter()
    timestamp = str(int(time.time()))

    assert _validate(adapter, _headers(timestamp)) is True


def test_grafana_pin_rejects_period_delimiter():
    adapter = _adapter()
    timestamp = str(int(time.time()))

    assert _validate(adapter, _headers(timestamp, delimiter=".")) is False


def test_other_routes_keep_period_delimiter():
    adapter = _adapter("generic")
    timestamp = str(int(time.time()))

    assert _validate(adapter, _headers(timestamp, delimiter=".")) is True
    assert _validate(adapter, _headers(timestamp, delimiter=":")) is False


def test_grafana_pin_requires_timestamp():
    adapter = _adapter()
    timestamp = str(int(time.time()))
    headers = _headers(timestamp)
    del headers["X-Webhook-Timestamp"]

    assert _validate(adapter, headers) is False


@pytest.mark.parametrize("offset", [
    -int(WEBHOOK_REPLAY_WINDOW_SECONDS) - 1,
    int(WEBHOOK_REPLAY_WINDOW_SECONDS) + 1,
])
def test_grafana_pin_rejects_stale_and_future_timestamps(offset):
    adapter = _adapter()
    timestamp = str(int(time.time()) + offset)

    assert _validate(adapter, _headers(timestamp)) is False


def test_grafana_pin_rejects_non_integer_timestamp():
    adapter = _adapter()

    assert _validate(adapter, _headers("not-an-integer")) is False


def test_grafana_pin_rejects_tampered_body():
    adapter = _adapter()
    timestamp = str(int(time.time()))

    assert _validate(adapter, _headers(timestamp), body=BODY + b"\n") is False


def test_grafana_pin_rejects_legacy_v1():
    adapter = _adapter()

    assert _validate(adapter, {"X-Webhook-Signature": _mac(BODY)}) is False


@pytest.mark.parametrize(("scheme", "signed_form"), [
    ("grafana", "<timestamp>:<body>"),
    ("generic", "<timestamp>.<body>"),
])
def test_legacy_v1_warning_matches_the_route_signature_form(scheme, signed_form, caplog):
    adapter = _adapter(scheme)

    with caplog.at_level(logging.WARNING, logger="gateway.platforms.webhook"):
        assert _validate(adapter, {"X-Webhook-Signature": _mac(BODY)}) is False

    warning = next(record.getMessage() for record in caplog.records
                   if "legacy body-only HMAC" in record.getMessage())
    assert signed_form in warning


@pytest.mark.parametrize("include_timestamp", [False, True])
def test_grafana_pin_rejects_mixed_v1_and_v2_headers(include_timestamp):
    adapter = _adapter()
    timestamp = str(int(time.time()))
    headers = {**_headers(timestamp), "X-Webhook-Signature": _mac(BODY)}
    if not include_timestamp:
        del headers["X-Webhook-Timestamp"]

    assert _validate(adapter, headers) is False


def _app(adapter: WebhookAdapter) -> web.Application:
    app = web.Application()
    from tests.gateway.fixtures.webhook_route_authority import mount_authority
    mount_authority(app, adapter)
    app.router.add_post("/webhooks/{route_name}", adapter._handle_webhook)
    return app


@pytest.mark.asyncio
async def test_grafana_replay_without_request_id_is_deduplicated():
    adapter = _adapter()
    captured = []

    async def capture(event):
        captured.append(event)

    adapter.handle_message = capture
    timestamp = str(int(time.time()))
    headers = {
        **_headers(timestamp),
        "Content-Type": "application/json",
    }

    async with TestClient(TestServer(_app(adapter))) as client:
        first = await client.post(f"/webhooks/{ROUTE}", data=BODY, headers=headers)
        replay = await client.post(f"/webhooks/{ROUTE}", data=BODY, headers=headers)
        first_payload = await first.json()
        replay_payload = await replay.json()

    assert [first.status, replay.status] == [202, 200]
    assert replay_payload["status"] == "duplicate"
    assert replay_payload["delivery_id"] == first_payload["delivery_id"]
    await async_wait_until(lambda: captured, what="the admitted Grafana event")
    assert len(captured) == 1
    assert captured[0].message_id == first_payload["delivery_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", [None, "static-grafana-request"])
async def test_grafana_distinct_alerts_have_distinct_signed_identities(request_id):
    adapter = _adapter()
    captured = []

    async def capture(event):
        captured.append(event)

    adapter.handle_message = capture
    timestamp = str(int(time.time()))
    other_body = BODY.replace(b'"cat":"test"', b'"cat":"other"')
    headers = {"Content-Type": "application/json"}
    if request_id is not None:
        headers["X-Request-ID"] = request_id

    async with TestClient(TestServer(_app(adapter))) as client:
        first = await client.post(
            f"/webhooks/{ROUTE}", data=BODY,
            headers={**headers, **_headers(timestamp, body=BODY)},
        )
        second = await client.post(
            f"/webhooks/{ROUTE}", data=other_body,
            headers={**headers, **_headers(timestamp, body=other_body)},
        )
        first_payload = await first.json()
        second_payload = await second.json()

    assert [first.status, second.status] == [202, 202]
    assert first_payload["delivery_id"] != second_payload["delivery_id"]
    await async_wait_until(lambda: len(captured) == 2, what="both distinct Grafana events")
    assert len(captured) == 2
    assert {event.message_id for event in captured} == {
        first_payload["delivery_id"], second_payload["delivery_id"],
    }
