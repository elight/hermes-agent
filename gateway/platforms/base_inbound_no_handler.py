"""Inbound events delivered while no gateway message handler is installed.

Two very different cases share this seam (moved out of ``base.py`` wholesale so the frozen
giant's line count stays whole — t_d73cf27e):

* **Drain-window withdrawal.** ``drain_gateway_runtime`` withdraws the ingress callback on
  purpose (fetching stopped first; admitting fresh turns mid-teardown was never the deal).
  Sync-based platforms keep delivering already-fetched events for a tick — the 2026-12-07
  stop silently lost an @-mention ~63 s into shutdown this way. While the runner is draining
  that is not a wiring defect: spool the message (the boot recovery pass replays it into the
  session transcript), acknowledge it visibly in chat, and WARN so the operator sees it.
* **Never-wired adapter.** Every inbound is discarded on an adapter that still polls and
  sends; say so loudly, once per adapter (#102260).
"""
import logging

logger = logging.getLogger("gateway.platforms.base")  # continuity with the operator-facing greps

# Reply-class text (never a warning, so warning suppression cannot hide it — t_d73cf27e).
INBOUND_TEARDOWN_ACK = (
    "⚠️ Hermes is stopping/restarting and can't start a turn right now. "
    "This message was saved into the session; if it still needs an answer, re-send it "
    "once Hermes is back."
)


async def handle_inbound_without_handler(adapter, event) -> bool:
    """Consume an inbound that arrived with no message handler installed; True = dropped here.

    Teardown-window events are spooled + acknowledged + warned; anything else falls to the
    once-per-adapter ERROR. The event is always consumed — the caller returns either way.
    """
    if await _handle_inbound_during_teardown(adapter, event):
        return True
    if not getattr(adapter, "_no_message_handler_logged", False):
        adapter._no_message_handler_logged = True
        logger.error("[%s] Dropping inbound message: no gateway message handler is installed on this "
                     "adapter. The adapter is connected and can send, but every inbound message is "
                     "discarded.", adapter.name)
    return True


async def _handle_inbound_during_teardown(adapter, event) -> bool:
    """Spool + acknowledge an inbound that arrived mid-drain; True when the drain owns it."""
    runner = getattr(adapter, "gateway_runner", None)
    if runner is None or not getattr(runner, "_draining", False):
        return False
    session_key = ""
    try:
        session_key = adapter._event_session_key(event)
    except Exception:
        logger.debug("[%s] Teardown-drop spool: session key derivation failed", adapter.name, exc_info=True)
    spooled = False
    if session_key:
        from gateway.shutdown_flush import spool_inbound_message_dropped
        spooled = spool_inbound_message_dropped(session_key, event) is not None
    logger.warning("[%s] Inbound during teardown (message handler withdrawn): %s; acknowledging in chat.",
                   adapter.name, "spooled for boot replay" if spooled else "NOT spooled (no session key)")
    try:
        await adapter.send(event.source.chat_id, INBOUND_TEARDOWN_ACK, metadata=event.metadata or None)
    except Exception:
        logger.debug("[%s] Teardown-drop ack send failed", adapter.name, exc_info=True)
    return True
