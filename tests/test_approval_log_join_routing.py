"""The approval-push join must be measurable in the real log FILES (t_637f52a3).

Review finding (principal-engineer, 2026-11-30): a caplog assertion proves a
record was emitted, not which file it lands in. The two join lines carry
different logger prefixes, and ``hermes_logging`` gates its file handlers by
component and by host mode:

- ``gateway.log`` exists only on ``mode="gateway"`` hosts (``hermes serve``) and
  takes the *gateway* component's prefixes (``gateway.*``, ``hermes_plugins.*``,
  ``plugins.platforms.*``, ``agent.memory_caller_scope``).
- ``tui_gateway.*`` lines belong to the *gui* component; they land in ``gui.log``
  on a ``mode="gui"`` host and are NOT written to ``gateway.log``.
- ``agent.log`` carries every component on every host.

The live desktop-chat approval on the TEST instance (card receipt
t637f52a3-live-repro, dashboard = gui host) measured exactly that split:
``gui.log``/``agent.log`` got the ``correlation=`` srq line; ``agent.log`` got
the ``request_id=`` prompt line and the push-relay ack; ``gateway.log`` had no
records at all because a dashboard host never attaches a gateway.log handler.

These tests stand up the real file handlers for both host modes and pin the
contract, so the join recipe can never again assume a line is in a file it was
never routed to. The line FORMATS are pinned to the production source strings.
"""

import inspect
import logging
import time

import pytest

import hermes_logging
from gateway import session_prompt_hooks
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from tui_gateway import server_requests

# The exact record producers and messages the live join was measured with.
JOIN_ID = "6a2abdf080da47a9ab8403f477e4411b"
LINE_A = (f"Server request approval srq-31147954ac6f written to repro-driver "
          f"(session=983421cd, correlation={JOIN_ID})")
LINE_B = f"Session prompt approval opened for session 983421cd (request_id={JOIN_ID})"


@pytest.fixture
def isolated_logging():
    """Detach every file handler the process already carries so this test's tmp
    home is the PRIMARY home (not a _adopt_secondary_home routing target), then
    restore the prior handler set so sibling tests keep their sink."""
    saved = hermes_logging._logging_initialized
    saved_handlers = logging.getLogger().handlers[:]
    for handler in saved_handlers:
        logging.getLogger().removeHandler(handler)
    hermes_logging._reset_queued_handlers()
    hermes_logging._logging_initialized = False
    yield
    for handler in list(logging.getLogger().handlers):
        logging.getLogger().removeHandler(handler)
        handler.close()
    for handler in saved_handlers:
        logging.getLogger().addHandler(handler)
    hermes_logging._reset_queued_handlers()
    hermes_logging._logging_initialized = saved


def _emit_under(home, name, msg):
    """Emit inside the owning home's scope, like production (see
    tests/gateway/test_multiplex_log_routing for the same pattern)."""
    token = set_hermes_home_override(home)
    try:
        logging.getLogger(name).info(msg)
    finally:
        reset_hermes_home_override(token)


def _wait_for(home, filename, needle, tries=100):
    """File handlers sit behind a QueueListener, so files are eventually
    consistent. Wait on a positive line: once present, every record emitted
    before it has been written too, so negative assertions after the barrier hold."""
    path = home / "logs" / filename
    for _ in range(tries):
        if path.exists() and needle in path.read_text():
            return True
        time.sleep(0.05)
    return False


def _read(home, filename):
    path = home / "logs" / filename
    return path.read_text() if path.exists() else ""


def test_the_join_line_formats_still_come_from_production_source():
    """The routed lines above must stay the lines the production code writes."""
    assert '"Session prompt %s opened for session %s (request_id=%s)"' in inspect.getsource(
        session_prompt_hooks)
    tsr_source = inspect.getsource(server_requests)
    assert "correlation=" in tsr_source and " written to " in tsr_source


def test_gateway_mode_lands_line_b_in_gateway_log_and_line_a_in_agent_log(tmp_path, isolated_logging):
    home = tmp_path / "gw"
    hermes_logging.setup_logging(hermes_home=home, log_level="INFO", mode="gateway")
    _emit_under(home, "gateway.session_prompt_hooks", LINE_B)
    _emit_under(home, "tui_gateway.server_requests", LINE_A)

    assert _wait_for(home, "gateway.log", LINE_B), (
        "the request_id line must be greppable in gateway.log on a gateway host")
    assert _wait_for(home, "agent.log", LINE_A), "agent.log carries every component"

    gateway_log = _read(home, "gateway.log")
    assert LINE_A not in gateway_log, (
        "the srq/correlation line is a tui_gateway (gui component) line; it is NOT routed to "
        "gateway.log — a join recipe must grep it from gui.log/agent.log, not gateway.log")
    assert LINE_B in _read(home, "agent.log")


def test_gui_mode_has_no_gateway_log_and_records_the_join_in_agent_log(tmp_path, isolated_logging):
    """The desktop/dashboard host (mode='gui'), which is where the live :10119 repro ran:
    there is no gateway.log; the join is measured in agent.log + gui.log."""
    home = tmp_path / "gui"
    hermes_logging.setup_logging(hermes_home=home, log_level="INFO", mode="gui")
    _emit_under(home, "gateway.session_prompt_hooks", LINE_B)
    _emit_under(home, "tui_gateway.server_requests", LINE_A)

    assert _wait_for(home, "gui.log", LINE_A), "the srq/correlation line lands in gui.log"
    assert _wait_for(home, "agent.log", LINE_B)
    assert LINE_A in _read(home, "agent.log")
    assert not (home / "logs" / "gateway.log").exists(), (
        "a gui host attaches no gateway.log handler — asserting the srq line there can never pass")
