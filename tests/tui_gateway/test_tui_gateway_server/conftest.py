"""Package-wide autouse fixtures for the tui_gateway server tests.

The three ``_telemetry_off`` / ``_neuter_agent_prewarm_timer`` /
``_reap_leaked_notification_pollers`` fixtures moved verbatim from the monolith:
they apply to every module of the package exactly as they applied to every test
of tests/tui_gateway/test_tui_gateway_server.py (t_37fdfa6e). ``_warm_turn_path``
and ``pytest_collection_modifyitems`` are new scaffolding that replace the two
execution-order guarantees the monolith's single file used to give (see their
docstrings).
"""
import threading
import time

import pytest

from tui_gateway import server

from ._helpers import _session


def pytest_collection_modifyitems(items):
    """Replay the monolith's execution order in single-process (solo) runs.

    The monolith WAS an order: tests are recorded there in an interleaving that
    some assertions rely on (e.g. tests comparing a prompt.submit response
    EXACTLY must run before the later clusters that legitimately persist a real
    user row under the shared default session key "session-key" — afterwards
    the result gains a user_row_id field). Splitting into topic modules turns
    cross-module discovery order alphabetical, which breaks those early tests;
    the canonical per-file runner is immune (one module per process, and each
    module already emits its defs in source order). Sorting the collected items
    by the tests' original monolith line restores the exact solo-run order, so
    the package runs the same sequence the single file ran — no test bodies,
    fixtures, or intra-module order are touched.
    """
    from ._orig_order import ORIG_LINE

    items.sort(key=lambda item: ORIG_LINE.get(item.originalname, 10 ** 9))


@pytest.fixture(autouse=True)
def _telemetry_off(monkeypatch):
    """Hermetic telemetry knob: the deployed gateway env exports
    HERMES_PERF_TELEMETRY=1 and every kanban worker shell inherits it, so
    "offline" must be a fixture guarantee, not runner luck (t_b38f0229 pin).
    """
    import perf_telemetry

    monkeypatch.setattr(perf_telemetry, "ENABLED", False)


@pytest.fixture(autouse=True)
def _neuter_agent_prewarm_timer(request, monkeypatch):
    """Stub the deferred agent pre-warm timer for every test in this module.

    ``session.create`` and non-eager ``session.resume`` fire a 50 ms
    background ``threading.Timer`` (``_schedule_agent_build``) that calls
    whatever ``server._make_agent`` is patched in AT FIRE TIME. Left live,
    a timer armed by one test outlives it and lands in the NEXT test's
    ``_make_agent`` mock, racily corrupting its captured state (the
    ``'tip' == 'cont_tip'`` flakes in the session_resume tests). Tests that
    exercise the deferred build itself opt back in with
    ``@pytest.mark.real_agent_prewarm``.
    """
    if request.node.get_closest_marker("real_agent_prewarm"):
        yield
        return
    monkeypatch.setattr(server, "_schedule_agent_build", lambda *a, **k: None)
    yield


@pytest.fixture(autouse=True)
def _reap_leaked_notification_pollers():
    """Stop and join notification pollers leaked by each test.

    session.init/create paths start a per-session poller daemon thread. A
    poller left running by one test steals-and-requeues events off the
    PROCESS-GLOBAL process_registry.completion_queue while a later test is
    asserting on it — the root cause of the flaky
    test_run_prompt_submit_requeues_all_unstarted_notifications_with_real_threading
    (two CI hits on unrelated PRs, Aug 2026). Set every registered poller's
    stop event (the loop wakes at least every 0.5s), then join with ONE
    small shared budget — never per-thread — so teardown stays O(seconds)
    for the whole file even when many tests leaked pollers.
    """
    yield
    pollers = [
        (stop, thread)
        for stop, thread in list(server._notification_pollers)
        if thread.is_alive()
    ]
    for stop, _thread in pollers:
        stop.set()
    deadline = time.time() + 3.0
    for _stop, thread in pollers:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        thread.join(timeout=remaining)
    server._notification_pollers[:] = [
        (stop, thread)
        for stop, thread in server._notification_pollers
        if thread.is_alive()
    ]


@pytest.fixture(scope="session", autouse=True)
def _warm_turn_path():
    """Run one throwaway prompt.submit turn through the real turn workers.

    The monolith's file order provided this for free: its opening
    clusters drove real turns, so every later test reached a turn path
    whose lazy import graph (~379 modules — agent.notification_presentation,
    the runtime-session stack, …; 2–3 s cold) was already hot, and the
    tests' 2 s submit-to-model budgets held. Splitting into topic modules
    removes that order (each module gets a fresh process in the canonical
    runner), so the first real turn of each process pays the cold-import
    cost — ``test_session_activate_returns_inflight_stream_before_completion``
    then misses ``started.wait(2)`` by a second. Warm the path once per
    process, before the first test.

    Hygiene: the session double carries the shared key "session-key", and
    a turn lease registered under it would refuse every later submit with
    SESSION_NOT_OWNED (4090) — the throwaway turn runs under a unique
    session key. Patched server attributes are restored, the session is
    dropped, and the warm worker threads are joined.
    """
    sid = "sid-conftest-warm"
    complete = threading.Event()
    saved = {name: getattr(server, name)
             for name in ("_get_db", "make_stream_renderer", "render_message",
                          "_emit", "_session_info")}

    class _WarmAgent:
        model = "warm"

        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            stream_callback("warm")
            return {"final_response": "warm", "messages": []}

    def _emit(event, _sid, payload=None):
        if event == "message.complete":
            complete.set()

    server._get_db = lambda: None
    server.make_stream_renderer = lambda cols: None
    server.render_message = lambda raw, cols: None
    server._session_info = lambda *args: {}
    server._emit = _emit
    server._sessions[sid] = _session(agent=_WarmAgent(), session_key=f"{sid}-key")
    threads_before = set(threading.enumerate())
    try:
        server.handle_request({"id": sid, "method": "prompt.submit",
                               "params": {"session_id": sid, "text": "warm"}})
        assert complete.wait(60), "the turn-path warm-up turn did not complete"
    finally:
        for name, value in saved.items():
            setattr(server, name, value)
        server._sessions.pop(sid, None)
        for thread in threading.enumerate():
            if (thread not in threads_before
                    and thread.name.startswith(("prompt-submit-", "prompt-turn-"))):
                thread.join(timeout=5)
