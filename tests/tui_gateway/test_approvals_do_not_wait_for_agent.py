"""Approval RPCs must not block on the deferred agent build.

``approval.pending``, ``approval.received`` and ``approval.respond`` read only
``session["session_key"]`` and hand it to ``tools/approval.py`` (a lock-guarded
table). None of them touches the agent. They are not in ``_LONG_HANDLERS``, so
they run inline on the socket's serial dispatch lane: while one of them sits in
``_wait_agent`` (30 s ceiling), EVERY frame queued behind it waits too —
``session.resume``, ``projects.list``, the client's ``ping``. The client times
out, tears the socket down, reconnects, resumes the same still-building sessions,
calls ``approval.pending`` again, and the loop repeats (six sockets in two
minutes from the iPhone on the LAN, 2026-12-06).

An approval cannot pre-exist its agent, so the answer for a never-built session
is the empty table. And a session whose agent is RE-building after a resume may
hold real pending approvals — those must stay answerable during the rebuild,
which is exactly the reconnect moment the durable-identity fallback (#91684)
serves. So the resolvers here are ``_sess_building`` (warm the build, never wait
on it), with no ``agent_ready`` gate on the table read.

``process.kill`` is the same sweep class: it reads ``session_key`` and the
process-global registry (background processes outlive the agent that started
them), so it answers while the agent is (re-)building too.

The rest of the class was closed in t_4cb0b4be (this file extended accordingly):

* The side-agent family (``prompt.background``, ``prompt.btw``,
  ``preview.restart``) admits via ``_sess_building`` and replies ``{task_id}``
  immediately; the build wait moved ONTO the spawned side thread
  (``_spawn_side_agent(wait_for_build=True)``), where stalling costs the serial
  lane nothing, and a failed build surfaces as ``error: …`` on the completion
  event.
* Handlers that genuinely read the built agent (``config.set``, ``rollback.*``,
  ``session.undo``, ``session.branch_whole``) moved to ``_LONG_HANDLERS`` so
  the wait runs on the RPC pool instead of the socket's serial lane.

The code-health rule at the bottom of this file therefore pins an absolute
invariant: NO inline method may reach the agent-build wait. It also catches any
new one the moment it is written.
"""

from __future__ import annotations

import ast
import threading
import time
from pathlib import Path

import pytest

from tui_gateway import server

TUI_DIR = Path(server.__file__).parent
ANSWER_CEILING_S = 0.2  # the acceptance bar; a stall is 30 s, so no flake margin matters


def building_session(tmp_path, sid: str) -> dict:
    """A session record whose deferred agent build has NOT completed."""
    session = {
        "agent": None,
        "agent_ready": threading.Event(),  # deliberately never set
        "agent_error": None,
        "attached_images": [],
        "cwd": str(tmp_path),
        "history": [],
        "history_lock": threading.RLock(),
        "history_version": 0,
        "image_counter": 0,
        "profile_home": str(tmp_path),
        "running": False,
        "session_key": f"{sid}-key",
        "transport": None,
    }
    server._sessions[sid] = session
    return session


@pytest.fixture
def no_build(monkeypatch):
    """Never let the real builder run — the point is the unfinished build."""
    monkeypatch.setattr(server, "_start_agent_build", lambda sid, session: None)


@pytest.fixture
def session(tmp_path, no_build, request):
    sid = f"approval-cold-{request.node.name}"
    record = building_session(tmp_path, sid)
    # Warm the one-time deferred imports these handlers do (``from tools import
    # approval``; the side-agent spawner's context/retirement chain; the
    # process.kill registry chain). On the real server these imports complete
    # long before the first RPC; measuring a fresh interpreter's module import
    # against the 200 ms build-wait budget would test the interpreter, not the
    # contract (t_1c262032: a cold first run pays the ``tools.process_registry``
    # import — measured 0.4-8 s on this fleet — INSIDE the timed process.kill
    # call, overrunning the ceiling exactly when host load stretches it). And
    # for the side-agent family it is more than timing: ``_set_session_context``
    # pulls in ``hermes_cli.profiles`` on the spawned thread, and a slow first
    # import leaves the module partially initialized in sys.modules while
    # conftest's autouse ``_reset_profile_list_cache`` teardown reads it — a
    # teardown AttributeError racing the daemon thread (t_4cb0b4be).
    import approval.gate as tools_approval  # moved name (t_2e675bba)
    import hermes_cli.profiles
    import hermes_cli.backend_retirement
    import agent.memory_provider
    import gateway.session_context
    import terminal_backends.process_registry  # the ONLY lazy import in the process.kill body
    yield sid, record
    server._sessions.pop(sid, None)


def call(method: str, params: dict) -> dict:
    """One frame through the same sync handler the inline lane runs."""
    return server._methods[method](1, params)


def answer_within_two_seconds(method: str, params: dict) -> tuple[dict, float]:
    """Dispatch on a helper thread so the RED case fails in ~2 s instead of
    parking the suite for the full 30 s ``_wait_agent`` ceiling. Returns the
    response and the handler's actual elapsed time (the measured contract)."""
    box: dict = {}

    def run() -> None:
        started = time.monotonic()
        box["response"] = call(method, params)
        box["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=2.0)
    assert not thread.is_alive(), (
        f"{method} did not answer within 2 s — it is waiting on the agent build")
    return box["response"], box["elapsed"]


# ── behaviour contract: a cold session answers, in order, fast ──────────────


def test_approval_pending_answers_empty_while_agent_is_building(session):
    sid, record = session

    response, elapsed = answer_within_two_seconds("approval.pending", {"session_id": sid})

    assert "error" not in response, response
    # No approval can exist before its agent does: the table for a never-built
    # session is provably empty, and that IS the right answer.
    assert response["result"] == {"approvals": []}
    assert elapsed < ANSWER_CEILING_S, f"answered in {elapsed:.3f}s"
    # The invariant that makes this a fix, not a coincidence: the build never
    # finished and the RPC answered anyway.
    assert not record["agent_ready"].is_set()


def test_cheap_rpc_behind_approval_pending_is_not_stalled(session):
    """The serial-lane contract the users feel: approval.pending then a second
    cheap inline frame must BOTH be answered promptly, in order."""
    sid, record = session

    first, first_elapsed = answer_within_two_seconds("approval.pending", {"session_id": sid})
    second, second_elapsed = answer_within_two_seconds(
        "image.detach", {"session_id": sid, "path": "/tmp/none.png"})

    assert "error" not in first, first
    assert "error" not in second, second
    assert first_elapsed + second_elapsed < 2 * ANSWER_CEILING_S, (
        f"round trips took {first_elapsed:.3f}s + {second_elapsed:.3f}s")
    assert not record["agent_ready"].is_set()


def test_approval_respond_answers_not_found_while_agent_is_building(session):
    sid, record = session

    response, elapsed = answer_within_two_seconds(
        "approval.respond", {"session_id": sid, "request_id": "req-gone", "choice": "once"})

    # The same not-found shape a stale request id gets — not an error, and not
    # a 30 s wait: there is nothing to resolve yet, and the client's tap must
    # settle its card instead of timing the socket to death.
    assert "error" not in response, response
    assert response["result"] == {"resolved": 0}
    assert elapsed < ANSWER_CEILING_S, f"answered in {elapsed:.3f}s"
    assert not record["agent_ready"].is_set()


def test_approval_received_acks_against_the_key_while_agent_is_building(session, monkeypatch):
    sid, record = session
    import approval.gate as approval

    calls: list = []
    monkeypatch.setattr(
        approval, "ack_gateway_approval",
        lambda key, request_id: calls.append((key, request_id)) or True)

    response, elapsed = answer_within_two_seconds(
        "approval.received", {"session_id": sid, "request_id": "req-1"})

    assert "error" not in response, response
    assert response["result"] == {"acknowledged": True}
    assert calls == [(f"{sid}-key", "req-1")]
    assert elapsed < ANSWER_CEILING_S, f"answered in {elapsed:.3f}s"
    assert not record["agent_ready"].is_set()


def test_process_kill_answers_not_found_while_agent_is_building(session):
    """Sweep: ``process.kill`` reads only ``session_key`` (background processes
    outlive the agent that started them, so this RPC must keep working — and
    answering — while the agent is (re-)building)."""
    sid, record = session

    # Hermetic pre-call, off the clock: the fixture warmed the module import,
    # this pays the body's remaining first-call work (``registry.get``'s lazy
    # completed-results read and prefix resolution). Only the second, identical
    # call is timed, so the 200 ms budget measures the handler's answer path —
    # the contract — and never a one-time cost (t_1c262032).
    warm = call("process.kill", {"session_id": sid, "process_id": "proc-gone"})
    assert warm["error"]["code"] == 4044

    response, elapsed = answer_within_two_seconds(
        "process.kill", {"session_id": sid, "process_id": "proc-gone"})

    assert response["error"]["code"] == 4044  # no such process — the not-found shape
    assert elapsed < ANSWER_CEILING_S, f"answered in {elapsed:.3f}s"
    assert not record["agent_ready"].is_set()


# ── side-agent family: admission is instant, the build wait lives on the side thread ──


@pytest.mark.parametrize("method,params", [
    ("prompt.background", {"text": "count to three"}),
    ("prompt.btw", {"text": "what is 2+2"}),
    ("preview.restart", {"url": "http://localhost:5173"}),
], ids=["background", "btw", "preview_restart"])
def test_side_agent_rpc_admits_while_agent_is_building(session, method, params):
    """``{task_id}`` is a promise about a side thread, not about the session's
    agent: admission must not sit out the build. The side thread waits for the
    build itself (and would report failure as ``error: …`` on the completion
    event); here it parks on a daemon thread, harmless and never joined."""
    sid, record = session

    response, elapsed = answer_within_two_seconds(method, {**params, "session_id": sid})

    assert "error" not in response, response
    assert response["result"]["task_id"]
    assert elapsed < ANSWER_CEILING_S, f"answered in {elapsed:.3f}s"
    assert not record["agent_ready"].is_set()


def test_side_agent_reports_a_failed_build_on_its_completion_event(session, monkeypatch):
    """The wait moved to the side thread must not swallow the failure: the
    client gets an ``error: …`` completion — which ``hermes_cli.gateway_side``
    re-raises as a client-side error — not silence."""
    sid, record = session
    record["agent_error"] = "provider_not_configured: no key"
    record["agent_ready"].set()  # a completed FAILED build: the wait resolves at once

    events: list = []
    monkeypatch.setattr(server, "_emit",
                        lambda event, sid_, payload: events.append((event, payload)))

    response, elapsed = answer_within_two_seconds(
        "prompt.background", {"session_id": sid, "text": "x"})

    assert "error" not in response, response
    assert elapsed < ANSWER_CEILING_S, f"answered in {elapsed:.3f}s"

    deadline = time.monotonic() + 2.0
    while not events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert events, "no completion event was emitted for the failed build"
    event, payload = events[0]
    assert event == "background.complete"
    assert payload["task_id"] == response["result"]["task_id"]
    assert payload["text"].startswith("error:")
    assert "provider_not_configured" in payload["text"]


@pytest.mark.parametrize("method", [
    "config.set", "rollback.list", "rollback.diff", "rollback.restore",
    "session.branch_whole", "session.undo",
])
def test_build_waiting_rpcs_are_pooled_off_the_serial_lane(method):
    """These read the live agent, so waiting on the build is legitimate — but
    the wait must run on the RPC pool. Inline, it holds every frame queued
    behind it (liveness pings included) out of the 30 s ceiling (t_4cb0b4be)."""
    assert method in server._LONG_HANDLERS


def test_cold_rpc_path_keeps_the_4001_and_durable_fallback(no_build, monkeypatch):
    """Not waiting must not weaken session validation: an unknown id still 4001,
    and approval.respond's durable-identity fallback still runs after it."""
    import approval.gate as approval

    # Unknown sid, unknown request_id: 4001 as before.
    response = call("approval.respond",
                    {"session_id": "nope", "request_id": "req-x", "choice": "once"})
    assert response["error"]["code"] == 4001

    # Unknown sid, but the request_id lives on another session's table: resolve.
    live = {"session_key": "fallback-live-key", "history": []}
    server._sessions["approval-cold-fallback"] = live
    resolve_calls: list = []
    try:
        monkeypatch.setattr(
            approval, "list_gateway_approvals",
            lambda key: [{"request_id": "req-91684"}] if key == "fallback-live-key" else [])
        monkeypatch.setattr(
            approval, "resolve_gateway_approval",
            lambda key, choice, **kw: resolve_calls.append((key, choice)) or 1)
        response = call("approval.respond", {
            "session_id": "gone-sid", "request_id": "req-91684", "choice": "once"})
    finally:
        server._sessions.pop("approval-cold-fallback", None)

    assert "error" not in response, response
    assert response["result"] == {"resolved": 1}
    assert resolve_calls == [("fallback-live-key", "once")]


# ── code-health rule: an inline handler never waits on an agent build ───────
#
# Detection is static (the whole point: a method added tomorrow is caught before
# review). A registered RPC "waits" when its decorator asks for a live session
# (``live=``/``live_session=True``) or its body reaches ``_sess``/``_wait_agent``
# (transitively through module-local helpers). Everything waiting on the build
# must run on the RPC pool (``_LONG_HANDLERS``); the leftovers below are known
# debt, each one genuinely touching ``session["agent"]``. Add a method here and
# you are stalling the socket lane — move it to ``_LONG_HANDLERS``, or resolve
# with ``_sess_building``/``_sess_nowait`` if the body needs only creation-time
# fields (session_key, cwd, history, profile_home, attached_images).

_BUILD_WAIT_NAMES = {"_sess", "_wait_agent", "_cfgset_await_agent"}
_REGISTRARS = {"method", "_session_method", "_rpc", "_scoped_rpc",
               "_guarded", "_profile_scoped_rpc", "_mcp_rpc"}
# ``live=`` (methods_session) and ``live_session=`` (methods_tools factories)
# are the two spellings of "resolve the session through _sess (waits)".
_LIVE_KEYWORDS = {"live", "live_session"}

# Helpers that run their body (and anything it waits on) on a SPAWNED thread
# rather than the caller's lane. ``_spawn_side_agent`` waits on the agent build
# inside the side-agent thread (``wait_for_build``) after its RPCs admitted via
# ``_sess_building``, so the side-agent family is off-lane (t_4cb0b4be).
# Adding a name here means proving the spawn happens before the wait.
_OFF_LANE_EXECUTORS = {"_spawn_side_agent"}

# Frozen debt: inline RPCs that genuinely need the built agent today.
#
# EMPTY since t_4cb0b4be (2026-12-07): the class is closed. The side-agent
# family waits on its own spawned thread; config.set, rollback.* and
# session.undo / session.branch_whole are in _LONG_HANDLERS so their legitimate
# build wait runs on the RPC pool. A new inline waiter must take one of the
# three sanctioned remedies — resolve with _sess_building/_sess_nowait
# (creation-time fields only), wait on a spawned side thread via
# _spawn_side_agent(wait_for_build=True), or move to _LONG_HANDLERS. It must
# never park the socket's serial lane behind the 30 s build wait (t_37db4569:
# nine reconnect storms, 2026-12-04..06).
ALLOWED_INLINE_BUILD_WAITERS: dict[str, str] = {}


def _called_names(node: ast.AST) -> set[str]:
    return {c.func.id for c in ast.walk(node)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}


def _live_flag(call: ast.Call) -> bool:
    return any(k.arg in _LIVE_KEYWORDS
               and isinstance(k.value, ast.Constant) and k.value.value is True
               for k in call.keywords)


def _registrations(tree: ast.Module):
    """Yield (rpc_name, waits_by_decorator, handler_node) for every registration."""
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            name = registrar = None
            waits = False
            handler: ast.AST = node
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Name) \
                        and dec.func.id in _REGISTRARS:
                    registrar = dec.func.id
                    if dec.args and isinstance(dec.args[0], ast.Constant) \
                            and isinstance(dec.args[0].value, str):
                        name = dec.args[0].value
                    waits = waits or _live_flag(dec)
            if registrar is not None and name is not None:
                yield name, waits, handler
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Call) \
                and isinstance(node.func.func, ast.Name) \
                and node.func.func.id in _REGISTRARS:
            # Statement form: _rpc("process.list", 5010, live_session=True)(fn)
            outer, inner = node, node.func
            name = inner.args[0].value if inner.args and \
                isinstance(inner.args[0], ast.Constant) else None
            if isinstance(name, str):
                yield name, _live_flag(inner), (outer.args[0] if outer.args else None)


def _used_names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _build_waiters_for_module(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    # Which module-local helpers reach a build wait? Transitive fixpoint over
    # named functions only (handlers are all literally named ``_``). The RPC
    # factories are excluded: they resolve the session THROUGH THEIR CALLERS'
    # live/live_session flag, so treating the wrapper as a waiter would blame
    # every cheap RPC it decorates. Off-lane executors are excluded for the
    # mirror reason: their waits run on the thread they spawn, not the lane.
    helper_calls: dict[str, set[str]] = {
        node.name: _called_names(node) for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name != "_" and node.name not in _REGISTRARS
        and node.name not in _OFF_LANE_EXECUTORS}
    helper_uses: dict[str, set[str]] = {
        node.name: _used_names(node) for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name != "_" and node.name not in _REGISTRARS
        and node.name not in _OFF_LANE_EXECUTORS}
    # Dispatch tables (``_CONFIG_SETTERS = {"model": _set_model, ...}``): a
    # function that mentions the table reaches everything the table can run.
    tables: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(
                node.value, (ast.Dict, ast.Tuple, ast.List, ast.Set)):
            members = {n.id for n in ast.walk(node.value)
                       if isinstance(n, ast.Name) and n.id in helper_calls}
            if members:
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        tables[t.id] = members
    # A "sink" is anything that reaches the build wait: the wait calls, a
    # waiting helper, or a table holding a waiting helper. Fixpoint both ways.
    sinks = set(_BUILD_WAIT_NAMES)
    waiting: set[str] = set()
    changed = True
    while changed:
        changed = False
        for name, uses in helper_uses.items():
            if name not in waiting and uses & sinks:
                waiting.add(name)
                changed = True
        for table, members in tables.items():
            if table not in sinks and (members & waiting or members & _BUILD_WAIT_NAMES):
                sinks.add(table)
                changed = True
        for name in waiting:
            if name not in sinks:
                sinks.add(name)
                changed = True
    waiters: set[str] = set()
    for name, waits, handler in _registrations(tree):
        if waits or (handler is not None and _used_names(handler) & sinks):
            waiters.add(name)
    return waiters


def test_inline_handlers_never_wait_on_the_agent_build():
    """Absolute rule: no inline (non-pool) RPC may reach the agent-build wait.
    A NEW inline waiter fails this test the moment it is written; keep it
    honest either way."""
    long_handlers = set(server._LONG_HANDLERS)
    found: dict[str, set[str]] = {}
    for path in sorted(TUI_DIR.glob("methods_*.py")):
        waiters = _build_waiters_for_module(path) - long_handlers
        if waiters:
            found[path.name] = waiters

    actual = {n for names in found.values() for n in names}
    assert actual == set(ALLOWED_INLINE_BUILD_WAITERS), (
        "inline RPCs waiting on the agent build drifted from the frozen list. "
        f"found in {sorted(found)}: {sorted(actual)}; "
        f"frozen: {sorted(ALLOWED_INLINE_BUILD_WAITERS)}. "
        "Rule: an inline handler never waits on an agent build — resolve with "
        "_sess_building/_sess_nowait (creation-time fields only), wait on a "
        "spawned side thread via _spawn_side_agent(wait_for_build=True), or "
        "move the method to _LONG_HANDLERS.")
    # Guard the guard: the detector still sees both registration spellings —
    # live=True (methods_session) and live_session=True (methods_tools).
    assert _build_waiters_for_module(TUI_DIR / "methods_session.py") >= \
        {"session.undo", "session.save", "session.branch"}, \
        "detector broke: live=True registrations are no longer detected"
    assert _build_waiters_for_module(TUI_DIR / "methods_tools.py") >= \
        {"process.list", "rollback.list", "rollback.diff", "rollback.restore"}, \
        "detector broke: live_session=True registrations are no longer detected"
