"""/api/status pays a bounded cost per poll, and its JSON is rendered off the event loop.

The busy-fleet RCA (t_61cb279e, follow-up card t_faaafaf3) measured, during live >5 s
``/api/status`` timeouts: FastAPI's ``serialize_response``/``jsonable_encoder`` recursion over
the status dict tree plus its ``json.dumps`` holding the loop that also serves the desktop
session WebSocket (MainThread 25 % of the busy GIL), every poll re-opening the session DB in
an AnyIO worker, and every poll running a full ``load_gateway_config()`` whose env transaction
invalidated the process-wide config cache — forcing full YAML re-parses on loop-resident
readers. These pins hold the three seams:

* the HTTP path returns a finished ``Response`` whose bytes were produced on a threadpool
  hop (FastAPI skips ``serialize_response`` for ``Response`` returns), byte-identical to what
  FastAPI's own ``jsonable_encoder`` + ``JSONResponse`` pipeline produced;
* an in-process caller (``request is None``) still gets the plain dict it always got;
* the per-poll session count and configured-platform set collapse inside a short TTL window
  and reload on producer swap, so per-case stubs stay authoritative.
"""

from __future__ import annotations

import asyncio
import collections
import ipaddress
import json
import re
import threading
import types
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import BaseModel, SecretBytes, SecretStr
from starlette.responses import Response

import hermes_cli.web_routers.status as status_router
import hermes_cli.web_server_gateway as _gw


def _fake_request():
    state = types.SimpleNamespace(auth_required=False)
    return types.SimpleNamespace(app=types.SimpleNamespace(state=state),
                                 state=types.SimpleNamespace())


def _stub_route_graph(monkeypatch):
    """Replace every disk/network collaborator of get_status with a fixed shape."""

    async def _gateway(_profile_dir, _health_url):
        return {"runtime": {}, "gateway_running": False, "gateway_state": "stopped",
                "gateway_platforms": {}, "gateway_exit_reason": None,
                "gateway_updated_at": None, "gateway_heartbeat_stale_s": None,
                "gateway_shared_with": None, "gateway_pid": None}

    async def _sessions():
        return 2

    async def _components(_gateway):
        return {"gateway": {"status": "ok"}}

    async def _pressure(_status, _home):
        return None

    monkeypatch.setattr(status_router, "_status_local_reads", lambda: {
        "version": "0.0-test", "config_version": 1, "latest_config_version": 1,
        "can_update_hermes": False, "nous_session_valid": False})
    monkeypatch.setattr(status_router, "_resolve_gateway_status", _gateway)
    monkeypatch.setattr(_gw, "_collect_profile_gateway_topology_cached", lambda: {
        "profiles": [], "parked_profiles": [], "gateway_mode": "none",
        "profile_platforms": {}, "gateways": []})
    monkeypatch.setattr(status_router, "_status_active_sessions", _sessions)
    monkeypatch.setattr(status_router, "_resolve_restart_drain_timeout", lambda: 5.0)
    monkeypatch.setattr(status_router, "_auth_gate_status", lambda: {
        "auth_required": False, "auth_providers": [], "auth_flows": [], "peer_access": 0})
    monkeypatch.setattr("hermes_cli.web_server.get_install_id", lambda: None, raising=False)
    monkeypatch.setattr("hermes_cli.shared_profile_warning.shared_profile_warning",
                        lambda: False, raising=False)
    monkeypatch.setattr(status_router, "_component_health", _components)
    monkeypatch.setattr(status_router, "_advisory_pressure", _pressure)
    # The token check itself is web_server's contract; here it must simply pass so the
    # handler reaches the render seam (the verified-True shape of a loopback bind).
    monkeypatch.setattr("hermes_cli.web_server._require_token", lambda _request: None,
                        raising=False)


class _Color(Enum):
    TEAL = "teal"


class _Level(Enum):
    ONE = 1


@pytest.mark.asyncio
async def test_http_caller_gets_a_response_rendered_off_the_event_loop(monkeypatch):
    _stub_route_graph(monkeypatch)
    seen: list[int] = []
    real_bytes = status_router._status_json_bytes

    def spy(payload):
        seen.append(threading.get_ident())
        return real_bytes(payload)

    monkeypatch.setattr(status_router, "_status_json_bytes", spy)
    loop_thread = threading.get_ident()

    response = await asyncio.wait_for(status_router.get_status(request=_fake_request()), 10)

    assert isinstance(response, Response), "the HTTP path must return a finished Response"
    assert response.media_type == "application/json"
    assert seen, "the status body was never rendered"
    assert seen[0] != loop_thread, "the status JSON was rendered on the event loop thread"
    body = json.loads(response.body)
    assert body["gateway_running"] is False and body["overall"] == "ok"


@pytest.mark.asyncio
async def test_inprocess_caller_still_gets_the_plain_dict(monkeypatch):
    _stub_route_graph(monkeypatch)
    rendered: list[int] = []
    real_bytes = status_router._status_json_bytes

    def spy(payload):
        rendered.append(1)
        return real_bytes(payload)

    monkeypatch.setattr(status_router, "_status_json_bytes", spy)

    payload = await asyncio.wait_for(status_router.get_status(), 10)

    assert isinstance(payload, dict) and payload["gateway_state"] == "stopped"
    assert not rendered, "the in-process contract never renders a Response body"


def test_rendered_bytes_match_fastapis_own_serialization_pipeline():
    """Byte-exact parity with ``JSONResponse(content=jsonable_encoder(payload))``."""
    from fastapi.encoders import jsonable_encoder
    from starlette.responses import JSONResponse

    class _Legacy:  # what jsonable_encoder degrades to a public-attrs dict
        def __init__(self):
            self.kind = "row"
            self._hidden = "never surfaces"

    payload = {
        "native": [1, 2.5, True, None, "über", {"nested": {"deep": ["x"]}}],
        "when": datetime(2026, 12, 9, 12, 30, 45, 123456),
        "place": Path("/home/u/.hermes/state.db"),
        "mode": _Color.TEAL,
        "ident": UUID("12345678-1234-5678-1234-567812345678"),
        "amount": Decimal("1.25"),
        "members": {"solo"},
        "blob": b"ab",
        "legacy": _Legacy(),
    }

    mine = status_router._render_status_response(payload)
    theirs = JSONResponse(content=jsonable_encoder(payload))

    assert mine.body == theirs.body
    assert mine.raw_headers == theirs.raw_headers


def test_new_value_types_degrade_to_strings_never_to_a_500():
    class _Fresh:
        def __init__(self):
            self.label = "fresh"

    body = status_router._status_json_bytes({"thing": _Fresh(), "raw": range(2)})
    parsed = json.loads(body)
    assert parsed["thing"] == {"label": "fresh"}
    assert isinstance(parsed["raw"], str)


# --------------------------------------------------------------------------------
# Encoder-mirror parity matrix (round-1 review, D1 + D2). The differential harness
# the reviewer attached (review-harness-t_faaafaf3.tar.gz) compares shape x position
# cells against the installed fastapi 0.133.1 pipeline; these pins hold every cell
# that is fixable, and pin as DOCUMENTED the ones that are not:
#   * binary bytes / range / slots-only objects -> the old pipeline raises (500),
#     this one degrades (base64 / str) — review-ordered degradations.
#   * tuple keys -> SAME-RAISE: jsonable_encoder encodes them to a list and dies on
#     unhashability; we leave them to json.dumps' own TypeError.
#   * the harness's shared one-shot generator "gen/top" cell is a harness artifact
#     (its old-side call consumes the generator before the new side sees it); fresh
#     generators vs fresh generators are pinned equal below instead.
# --------------------------------------------------------------------------------

_KEY_PARITY_SHAPES = {
    "native-str": "k", "native-int": 7, "native-float": 1.5, "native-bool": True,
    "native-none": None,
    "datetime": datetime(2026, 12, 9), "date": date(2026, 1, 1),
    "timedelta": timedelta(seconds=90), "Path": Path("/k"), "enum": _Color.TEAL,
    "intenum": _Level.ONE, "uuid": UUID("12345678-1234-5678-1234-567812345678"),
    "bytes": b"k", "Decimal": Decimal("1.25"), "pattern": re.compile("a+"),
    "secret": SecretStr("s"), "ip": ipaddress.IPv4Address("1.2.3.4"),
}


def test_non_native_dict_keys_match_fastapis_pipeline():
    """json.dumps never consults default= for keys; the seam must encode them the way
    FastAPI's recursive jsonable_encoder key walk did — byte-identically, or not at all."""
    from fastapi.encoders import jsonable_encoder
    from starlette.responses import JSONResponse

    for name, key in _KEY_PARITY_SHAPES.items():
        for payload in ({key: {"v": 1}}, {"outer": {key: 1}}):
            mine = status_router._status_json_bytes(payload)
            theirs = JSONResponse(content=jsonable_encoder(payload)).body
            assert mine == theirs, f"key shape {name}: {mine!r} != {theirs!r}"


def test_tuple_keys_raise_exactly_where_fastapis_pipeline_raises():
    from fastapi.encoders import jsonable_encoder
    with pytest.raises(TypeError):
        jsonable_encoder({("a", "b"): 1})
    with pytest.raises(TypeError):
        status_router._status_json_bytes({("a", "b"): 1})


def test_exotic_keys_never_take_the_liveness_probe_to_a_500():
    """The D1 shape: a stray Path/datetime-keyed dict inside the status tree must
    render, not propagate TypeError out of the render seam."""
    body = status_router._status_json_bytes(
        {"paths": {Path("/k"): [datetime(2026, 1, 1)]}, "ok": True})
    assert json.loads(body) == {"paths": {"/k": ["2026-01-01T00:00:00"]}, "ok": True}


def test_key_retry_rebuilds_a_copy_and_leaves_the_shared_payload_untouched():
    """Status values come out of shared TTL caches: normalization must not rewrite
    the caller's tree in place or the next consumer sees stringified keys."""
    payload = {Path("/k"): [{"nested": {datetime(2026, 1, 1): 1}}]}
    status_router._status_json_bytes(payload)
    assert list(payload) == [Path("/k")]
    assert list(payload[Path("/k")][0]["nested"]) == [datetime(2026, 1, 1)]


def test_fresh_iterables_and_pydantic_values_match_fastapis_pipeline():
    from fastapi.encoders import jsonable_encoder
    from starlette.responses import JSONResponse

    class _Model(BaseModel):
        when: datetime
        amt: Decimal
        token: SecretStr

    model = _Model(when=datetime(2026, 1, 2, 3, 4, 5), amt=Decimal("1.5"),
                   token=SecretStr("hunter2"))

    def payload():  # fresh generator each call — a generator is one-shot
        return {"gen": (i for i in range(2)), "queue": collections.deque([1, 2]),
                "model": model, "secret": SecretStr("hunter2"),
                "secret_bytes": SecretBytes(b"hunter2"), "whole": model}

    mine = status_router._status_json_bytes(payload())
    theirs = JSONResponse(content=jsonable_encoder(payload())).body
    assert mine == theirs
    assert b"hunter2" not in mine, "the plaintext secret must never reach the wire"


def test_decimal_int_rule_matches_the_encoder():
    """decimal_encoder renders exponent>=0 Decimals as int (2 not 2.0)."""
    from fastapi.encoders import jsonable_encoder
    from starlette.responses import JSONResponse
    for payload in ({"d": Decimal(2)}, [Decimal(2)], Decimal("1.25")):
        assert status_router._status_json_bytes(payload) == \
            JSONResponse(content=jsonable_encoder(payload)).body


def test_documented_degradations_where_the_old_pipeline_would_500():
    """Review-ordered degradations (D2): pin them so a future "fix" toward a raise is
    caught. The old pipeline raises on each; this seam renders a documented value."""
    from fastapi.encoders import jsonable_encoder

    class _Slotted:
        __slots__ = ("k",)

        def __init__(self):
            self.k = 1

    with pytest.raises(UnicodeDecodeError):
        jsonable_encoder(b"\xff\xfe")
    with pytest.raises(ValueError):
        jsonable_encoder(range(2))
    with pytest.raises(ValueError):
        jsonable_encoder(_Slotted())
    assert status_router._status_json_bytes(b"\xff\xfe") == b'"//4="'
    assert status_router._status_json_bytes({"k": range(2)}) == b'{"k":"range(0, 2)"}'
    assert json.loads(status_router._status_json_bytes(_Slotted()))  # str(obj) degrade


@pytest.mark.asyncio
async def test_active_session_count_collapses_within_the_window(monkeypatch):
    calls: list[int] = []

    def fake_count():
        calls.append(1)
        return len(calls)

    monkeypatch.setattr(status_router, "_count_status_active_sessions", fake_count)
    monkeypatch.setattr(status_router, "_session_db_path_for_profile",
                        lambda _profile: Path("/sandbox/state.db"))
    monkeypatch.setattr(status_router, "_ACTIVE_SESSIONS_CACHE",
                        {"key": None, "ts": 0.0, "value": None})
    monkeypatch.setattr(status_router, "_ACTIVE_SESSIONS_CACHE_TTL", 60.0)

    assert await status_router._status_active_sessions() == 1
    assert await status_router._status_active_sessions() == 1  # served from the window
    assert len(calls) == 1

    monkeypatch.setattr(status_router, "_ACTIVE_SESSIONS_CACHE_TTL", -1.0)  # expire it
    assert await status_router._status_active_sessions() == 2
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_active_session_count_is_not_shared_across_profile_scopes(monkeypatch):
    paths = iter([Path("/sandbox/alpha/state.db"), Path("/sandbox/beta/state.db")])
    current = {"path": next(paths)}

    def fake_count():
        # The real counter reads whatever store the active scope points at.
        return 7 if current["path"].match("/sandbox/alpha/*") else 8

    monkeypatch.setattr(status_router, "_count_status_active_sessions", fake_count)
    monkeypatch.setattr(status_router, "_session_db_path_for_profile",
                        lambda _profile: current["path"])
    monkeypatch.setattr(status_router, "_ACTIVE_SESSIONS_CACHE",
                        {"key": None, "ts": 0.0, "value": None})
    monkeypatch.setattr(status_router, "_ACTIVE_SESSIONS_CACHE_TTL", 60.0)

    assert await status_router._status_active_sessions() == 7
    # A different scope's poll inside the TTL window must miss the warm entry.
    current["path"] = next(paths)
    assert await status_router._status_active_sessions() == 8


@pytest.mark.asyncio
async def test_failed_session_count_is_not_pinned_for_the_window(monkeypatch):
    state = {"n": 0}

    def flaky_count():
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("db wedged")
        return 4

    monkeypatch.setattr(status_router, "_count_status_active_sessions", flaky_count)
    monkeypatch.setattr(status_router, "_session_db_path_for_profile",
                        lambda _profile: Path("/sandbox/state.db"))
    monkeypatch.setattr(status_router, "_ACTIVE_SESSIONS_CACHE",
                        {"key": None, "ts": 0.0, "value": None})
    monkeypatch.setattr(status_router, "_ACTIVE_SESSIONS_CACHE_TTL", 60.0)

    assert await status_router._status_active_sessions() == 0  # unchanged failure shape
    assert await status_router._status_active_sessions() == 4  # retried, then cached
    assert await status_router._status_active_sessions() == 4
    assert state["n"] == 2


def test_configured_platforms_cache_collapses_and_follows_loader_swap(monkeypatch):
    calls: list[str] = []

    def loader_a():
        calls.append("a")
        return {"telegram"}

    def loader_b():
        calls.append("b")
        return {"discord"}

    monkeypatch.setattr(_gw, "_load_configured_gateway_platforms", loader_a)
    monkeypatch.setattr(_gw, "_CONFIGURED_PLATFORMS_CACHE",
                        {"key": None, "ts": 0.0, "data": None})
    monkeypatch.setattr(_gw, "_CONFIGURED_PLATFORMS_CACHE_TTL", 60.0)

    assert _gw._configured_gateway_platforms_cached() == {"telegram"}
    assert _gw._configured_gateway_platforms_cached() == {"telegram"}
    assert calls == ["a"], "concurrent-window polls must collapse to one load"

    monkeypatch.setattr(_gw, "_load_configured_gateway_platforms", loader_b)
    assert _gw._configured_gateway_platforms_cached() == {"discord"}, \
        "a per-case loader stub has to win over a warm cache (producer-identity miss)"
    assert calls == ["a", "b"]

    monkeypatch.setattr(_gw, "_CONFIGURED_PLATFORMS_CACHE_TTL", -1.0)  # expire it
    assert _gw._configured_gateway_platforms_cached() == {"discord"}
    assert calls == ["a", "b", "b"]


def test_configured_platforms_cache_is_not_shared_across_config_scopes(monkeypatch):
    calls: list[str] = []
    current = {"path": Path("/sandbox/config.yaml")}

    def loader():
        calls.append(str(current["path"]))
        return {"telegram"}

    monkeypatch.setattr(_gw, "_load_configured_gateway_platforms", loader)
    monkeypatch.setattr("hermes_cli.config.get_config_path", lambda: current["path"])
    monkeypatch.setattr(_gw, "_CONFIGURED_PLATFORMS_CACHE",
                        {"key": None, "ts": 0.0, "data": None})
    monkeypatch.setattr(_gw, "_CONFIGURED_PLATFORMS_CACHE_TTL", 60.0)

    assert _gw._configured_gateway_platforms_cached() == {"telegram"}
    assert _gw._configured_gateway_platforms_cached() == {"telegram"}
    assert calls == ["/sandbox/config.yaml"], "same scope collapses inside the window"

    # A ``?profile=`` poll computes under a different config scope: the warm default-scope
    # entry must not answer it.
    current["path"] = Path("/sandbox/profiles/beta/config.yaml")
    assert _gw._configured_gateway_platforms_cached() == {"telegram"}
    assert calls == ["/sandbox/config.yaml", "/sandbox/profiles/beta/config.yaml"]


def test_failing_platform_loader_propagates_without_polluting_the_cache(monkeypatch):
    def _boom():
        raise RuntimeError("config unreadable")

    monkeypatch.setattr(_gw, "_load_configured_gateway_platforms", _boom)
    monkeypatch.setattr(_gw, "_CONFIGURED_PLATFORMS_CACHE",
                        {"key": None, "ts": 0.0, "data": None})
    monkeypatch.setattr(_gw, "_CONFIGURED_PLATFORMS_CACHE_TTL", 60.0)

    with pytest.raises(RuntimeError):
        _gw._configured_gateway_platforms_cached()
    assert _gw._CONFIGURED_PLATFORMS_CACHE["data"] is None

    monkeypatch.setattr(_gw, "_load_configured_gateway_platforms", lambda: {"matrix"})
    assert _gw._configured_gateway_platforms_cached() == {"matrix"}
