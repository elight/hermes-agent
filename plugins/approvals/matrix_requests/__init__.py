"""matrix-requests: REQUESTS-channel approval bridge + agent asks (Evan-designed).

Every request an agent needs from the authority (Evan) lands in one Matrix
room named REQUESTS: thread root + explicit ``m.mentions`` + a ❓ reaction.
Conversation happens on the thread. Only an explicit verdict acts.

Two delivery paths, one registry:

* **Approval gates** ride the host-owned plugin approval-transport seam
  (``hermes_cli/approval_transport.py``). When ``security.approval.transport:
  matrix-requests`` is selected, every gate — gateway/worker sessions included
  — routes its prompt here instead of a surface nobody is watching. The gate
  thread POSTs the request, polls the thread for the authority's verdict until
  the host deadline, flips ❓→👍/👎, and returns a correlated
  ``ApprovalDecision``; timeout/scope/persistence stay host-owned and
  fail-closed. Nothing is mirrored "for later": the gate itself waits here.
* **Agent asks** (kanban-card decisions, blocking clarifications) go out via
  the ``requests_*`` tools. There is no background poller: the originating
  agent owns its request (``requests_await`` collects the thread replies, the
  agent judges satisfaction — a heuristic, not a string match — and
  ``requests_resolve`` flips the emoji). A cron orphan scan flags abandoned
  requests to the authority; it never judges.

Nothing here starts a ``/sync`` (it would steal events from the live adapter's
device): intake is REST pagination on ``/messages``, outbound is direct
``/send`` PUTs, credentials reuse the profile's stored access token.
"""
from __future__ import annotations

import functools
import logging

logger = logging.getLogger("matrix_requests")

__all__ = ["register"]

_TOOLS = (
    ("requests_post",
     "Post a request to the REQUESTS Matrix room (thread root + explicit "
     "m.mentions for the authority + ❓ reaction). kind is 'clarify' or "
     "'card_decision'. Approval-gate prompts are bridged automatically by "
     "the matrix-requests transport, never posted manually. The body is "
     "checked server-side against the requests-room format (What:/Why:/Cost: "
     "lines, line-1 mention, mechanical humanizer rules): a failing body is "
     "REFUSED before send and 'violations' lists every problem for fix and "
     "resubmit; a passing body sends and 'warnings' carries advice. Returns "
     "request_id and root_event_id.",
     {
         "type": "object",
         "properties": {
             "kind": {"type": "string", "enum": ["clarify", "card_decision"]},
             "question": {"type": "string",
                          "description": "The ask in requests-room anatomy: "
                                         "line-start 'What:', 'Why:' and "
                                         "'Cost:' lines, self-contained. "
                                         "Bodies missing the anatomy are "
                                         "refused before send."},
             "card_id": {"type": "string", "description": "Kanban card id, if this is about one."},
             "mention_user_ids": {"type": "array", "items": {"type": "string"},
                                  "description": "Extra full Matrix user ids to @-mention."},
         },
         "required": ["kind", "question"],
     },
     False),
    ("requests_list",
     "List REQUESTS-channel requests from the shared registry "
     "(default: all non-terminal ones owned by this profile).",
     {
         "type": "object",
         "properties": {
             "state": {"type": "string",
                       "description": "Comma list of open,answered,done,expired,orphaned. "
                                      "Empty = open,answered."},
             "mine": {"type": "boolean", "description": "Only this profile's requests (default true)."},
         },
     },
     False),
    ("requests_poll",
     "Fetch one request's current registry state plus any authority thread "
     "replies recorded so far (live room read, non-blocking).",
     {
         "type": "object",
         "properties": {"request_id": {"type": "string"}},
         "required": ["request_id"],
     },
     True),
    ("requests_await",
     "Block until the authority replies on a request's thread (or timeout). "
     "The reply is returned verbatim with a deterministic verdict hint; YOU "
     "judge whether the answer is satisfactory — only an explicit verdict "
     "closes the request.",
     {
         "type": "object",
         "properties": {
             "request_id": {"type": "string"},
             "timeout": {"type": "integer", "description": "Seconds to wait (default 1800, max 7200)."},
         },
         "required": ["request_id"],
     },
     True),
    ("requests_resolve",
     "Close YOUR OWN request after judging the authority's answer: redacts ❓ "
     "and adds 👍 (satisfactory) or 👎 (declined/insufficient) on the thread "
     "root, marks the registry done. Quote the authority's words verbatim in "
     "the note and on the card.",
     {
         "type": "object",
         "properties": {
             "request_id": {"type": "string"},
             "note": {"type": "string", "description": "Why the answer is (in)sufficient, with a quote."},
             "declined": {"type": "boolean", "description": "True to flip to 👎 instead of 👍."},
         },
         "required": ["request_id", "note"],
     },
     False),
)


def _safe(fn):
    """Tool handlers fail open with the error in the payload: a broken bridge
    must never take down the agent process that loads it."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            logger.warning("matrix-requests: tool %s failed", fn.__name__, exc_info=True)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return wrapper


def register(ctx) -> None:
    from .transport import present

    ctx.register_approval_transport("matrix-requests", present)

    from . import asks

    handlers = {
        "requests_post": asks.tool_requests_post,
        "requests_list": asks.tool_requests_list,
        "requests_poll": asks.tool_requests_poll,
        "requests_await": asks.tool_requests_await,
        "requests_resolve": asks.tool_requests_resolve,
    }
    for name, description, schema, _blocking in _TOOLS:
        # All handlers are synchronous: requests_await sleeps on its own tool
        # worker thread, which is exactly where a multi-hour human wait belongs.
        ctx.register_tool(
            name=name, toolset="matrix_requests", description=description,
            schema=schema, handler=_safe(handlers[name]),
        )
