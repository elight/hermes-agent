"""Notification ownership decisions are cached per (session, event) for a few seconds.

Measured 2026-12-06 (flame graphs attached to t_fa5d1f82): every hosted session's poller
re-ran the full ownership fan-out for every parked/foreign event every 0.5 s tick — ~50 % of
the dashboard process CPU, most of it profile-store re-opens and Path.resolve. The decision
depends only on (this session's identity view, the event's addressing fields) plus live session
state that changes far slower than 0.5 s, so a short TTL cache collapses the repeated work.

Tests go through ``tui_gateway.server``: session_notifications bodies are rebound onto
server.py's globals at install (method_ctx.bind_module), so the live functions resolve
``time`` and the cache dict in SERVER's namespace; the split module's own copies are unbound.
"""

import pytest

from tui_gateway import server


def _sess(key: str, **extra) -> dict:
    session = {"session_key": key, "agent": None, "profile_home": ""}
    session.update(extra)
    return session


@pytest.fixture(autouse=True)
def _clean_cache():
    # bind_module copies the dict by reference: both views are the same object.
    server._OWNERSHIP_DECISION_CACHE.clear()
    yield
    server._OWNERSHIP_DECISION_CACHE.clear()


def _counting_probe(monkeypatch):
    calls = []
    real = server._session_owns_notification_event_uncached

    def counted(sid, session, evt):
        calls.append((sid, evt.get("session_key")))
        return real(sid, session, evt)

    monkeypatch.setattr(server, "_session_owns_notification_event_uncached", counted)
    return calls


def test_repeated_decision_for_same_sid_and_event_is_cached(monkeypatch):
    calls = _counting_probe(monkeypatch)
    evt = {"session_key": "k1"}
    session = _sess("k1")
    assert server._session_owns_notification_event("sid1", session, evt) is True
    assert server._session_owns_notification_event("sid1", session, evt) is True
    assert server._session_owns_notification_event("sid1", session, evt) is True
    assert len(calls) == 1


def test_different_sid_gets_its_own_decision(monkeypatch):
    calls = _counting_probe(monkeypatch)
    evt = {"session_key": "k1"}
    session = _sess("other")
    assert server._session_owns_notification_event("sidA", session, evt) is False
    assert server._session_owns_notification_event("sidB", session, evt) is False
    assert len(calls) == 2


def test_cache_expires_after_ttl(monkeypatch):
    calls = _counting_probe(monkeypatch)

    class Clock:
        t = 1000.0

        @staticmethod
        def monotonic():
            return Clock.t

    monkeypatch.setattr(server, "time", Clock)
    evt = {"session_key": "k1"}
    session = _sess("k1")
    server._session_owns_notification_event("sid1", session, evt)
    Clock.t += server.OWNERSHIP_DECISION_TTL_SECONDS - 0.1
    server._session_owns_notification_event("sid1", session, evt)
    assert len(calls) == 1, "still within the TTL window"
    Clock.t += 0.2
    assert server._session_owns_notification_event("sid1", session, evt) is True
    assert len(calls) == 2, "expired entry recomputes"


def test_startup_replay_delegations_bypass_the_cache(monkeypatch):
    calls = _counting_probe(monkeypatch)
    evt = {"type": "async_delegation", "startup_replay": True, "session_key": "k1"}
    session = _sess("k1")
    server._session_owns_notification_event("sid1", session, evt)
    server._session_owns_notification_event("sid1", session, evt)
    assert len(calls) == 2, "live-transport freshness matters: never cache these"


def test_finalized_session_bypasses_the_cache(monkeypatch):
    calls = _counting_probe(monkeypatch)
    evt = {"session_key": "k1"}
    session = _sess("k1", _finalized=True)
    assert server._session_owns_notification_event("sid1", session, evt) is False
    session.pop("_finalized")
    assert server._session_owns_notification_event("sid1", session, evt) is True
    assert len(calls) == 2, "a session leaving/entering _finalized must not ride a stale TRUE"


def test_cache_stays_bounded(monkeypatch):
    _counting_probe(monkeypatch)
    session = _sess("k1")
    for i in range(6000):
        server._session_owns_notification_event(f"sid{i}", session, {"session_key": f"k{i}"})
    assert len(server._OWNERSHIP_DECISION_CACHE) <= server.OWNERSHIP_DECISION_CACHE_LIMIT
