"""The process-wide reasoning-effort storm cooldown (t_2accb7a2).

The 2026-12-12 storm: gozer's radiance build dropped ``medium`` from its effort vocabulary;
a gateway lane respawned a fresh agent per turn, and every fresh agent re-earned the same
400 with the same request shape, every few seconds, for 14 minutes. The per-agent verdict
(``_reasoning_effort_rejected``) could not help agents that did not exist yet, and route
moves deliberately RE-ARM a spent repair (welcome-tier heals are real), so the guard is a
STORM detector: below the threshold every agent may still re-learn once; once one shape is
refused repeatedly within seconds, the cooldown holds and the shape stops being sent.
"""
import pytest

from agent.route_verdicts import (
    _STORM_KEY_CAP, _STORM_THRESHOLD, note_route_effort_rejected,
    reset_route_effort_memo, route_effort_rejected,
)
from tests.agent.test_reasoning_disable_recovery import (
    _WireAgent, _recover, _wire_reasoning_config,
)

# Verbatim journal line, radiance-2.1.x on gozer (192.168.1.17:8080), 2026-12-12 09:56:04.
_RADIANCE_21_400 = ("Error code: 400 - {'error': {'message': 'Unexpected reasoning effort "
                    "medium. Supported efforts are xhigh, high, low and off.', "
                    "'type': 'BadRequestError', 'param': None, 'code': 400}}")


@pytest.fixture(autouse=True)
def _clean_cooldown():
    reset_route_effort_memo()
    yield
    reset_route_effort_memo()


class _Route:
    def __init__(self, provider="custom:gozer", base_url="http://192.168.1.17:8080/v1",
                 model="flashnext"):
        self.provider = provider
        self.base_url = base_url
        self.model = model


def test_below_threshold_never_suppresses():
    """One or two rejections do not arm the cooldown: a route whose vocabulary heals may be
    re-learned (``test_route_verdicts_route_moves`` pins the re-arm doctrine)."""
    route = _Route()
    assert note_route_effort_rejected(route, "medium") is False
    assert route_effort_rejected(route, "medium") is False
    assert note_route_effort_rejected(route, "medium") is False
    assert route_effort_rejected(route, "medium") is False


def test_threshold_rejections_in_window_arm_the_cooldown():
    route = _Route()
    armed = False
    for i in range(_STORM_THRESHOLD):
        armed = note_route_effort_rejected(route, "medium") or armed
    assert armed is True, "the arming rejection reports the storm"
    assert route_effort_rejected(route, "MEDIUM") is True  # spelling-tolerant like the wire
    assert route_effort_rejected(route, "high") is False  # another level may be fine
    assert route_effort_rejected(_Route(model="other"), "medium") is False  # another model
    assert route_effort_rejected(_Route(base_url="http://other.example/v1"), "medium") is False
    # Re-arming reports False (logged once per storm):
    assert note_route_effort_rejected(route, "medium") is False


def test_window_forgets_old_stamps():
    import agent.route_verdicts as rv
    route = _Route()
    for _ in range(_STORM_THRESHOLD - 1):
        note_route_effort_rejected(route, "medium")
    key = rv._effort_memo_key(route, "medium")
    rv._effort_rejections[key] = [t - rv._STORM_WINDOW_S - 1 for t in rv._effort_rejections[key]]
    assert note_route_effort_rejected(route, "medium") is False  # stale stamps forgotten
    assert route_effort_rejected(route, "medium") is False


def test_cooldown_expires():
    import agent.route_verdicts as rv
    route = _Route()
    for _ in range(_STORM_THRESHOLD):
        note_route_effort_rejected(route, "medium")
    assert route_effort_rejected(route, "medium") is True
    key = rv._effort_memo_key(route, "medium")
    rv._effort_cooldown_until[key] = rv.time.monotonic() - 1  # force expiry
    assert route_effort_rejected(route, "medium") is False
    assert key not in rv._effort_cooldown_until  # expired entries leave on read


def test_storm_memory_is_bounded():
    route = _Route()
    for i in range(_STORM_KEY_CAP + 10):
        for _ in range(_STORM_THRESHOLD):
            note_route_effort_rejected(route, f"effort-{i}")
    import agent.route_verdicts as rv
    assert len(rv._effort_rejections) <= _STORM_KEY_CAP
    assert route_effort_rejected(route, f"effort-{_STORM_KEY_CAP + 9}") is True  # newest kept


def test_storm_of_fresh_agents_self_extinguishes():
    """The storm, in miniature: each fresh agent re-learns (one 400 each) until the cooldown
    arms; the next fresh agent never re-sends the refused level — it runs on the route
    default instead, which is exactly what the rejection rung's own retry uses."""
    for _ in range(_STORM_THRESHOLD):
        agent = _WireAgent({"enabled": True, "effort": "medium"})
        assert _wire_reasoning_config(agent) == {"enabled": True, "effort": "medium"}, \
            "below the threshold the request shape still goes out (re-arm is real)"
        _recover(agent, _RADIANCE_21_400)  # one 400 per fresh agent, like the storm lane

    suppressed = _WireAgent({"enabled": True, "effort": "medium"})
    assert _wire_reasoning_config(suppressed) is None, \
        "once armed, the cooldown must stop the shape before it is sent again"

    other = _WireAgent({"enabled": True, "effort": "high"})
    assert _wire_reasoning_config(other) == {"enabled": True, "effort": "high"}, \
        "the cooldown binds to the refused level only"
