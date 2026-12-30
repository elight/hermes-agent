"""Grammar of dead-worker crash error text: wrapper split + fingerprint.

The fingerprint lives here (extracted by t_d63d98a8) for two reasons:
``kanban_db_dispatch`` sits at its FILE_LINES ratchet and may only shrink,
and the split must be shared by dispatch's systemic detection and the
healer's shared-failure sweep so both group crashes identically.

Three producers stitch a dead-worker error together:

    dispatcher       ``pid 3743635 exited with code 1``          death clause
    owner recovery   `` [managed worker lost: ...]``             note, spliced
                     (``kanban_owner_recovery.apply_attempt_note``) right
                     before the separator
    dispatcher tail  `` Worker's last output: '<tail>'``         worker's own
                     words, appended ``repr()``-quoted

The OLD fingerprint cut the whole stitch at 80 characters — inside the
wrapper — so every lost-managed-worker death shared one fingerprint no
matter what the worker actually died of, and the healer grouped unrelated
crashes into one fake incident (board island-of-misfit-cards, 2026-12-03
00:52:53: 16 members whose parks spanned 4 prior days; parent evidence
t_3def6189). The fingerprint is now ``death clause | owner note | worker
tail``, each part normalized: the wrapper says WHICH recovery path booked
the death, the tail says WHY the worker died. Same wrapper AND same tail
groups; same wrapper with different tails does not.

Text that does not match this grammar (e.g. ``cannot create restart-safe
systemd scope ...``) keeps the old first-80 rule — the systemd-scope
cluster depends on it. Only the dispatcher's own crash grammar triggers
the split (the head must start with the death clause), so worker output
that merely quotes the separator can never fake one.

Every component is NORMALIZED BEFORE IT IS TRUNCATED: the 80-character
window is spent on the cause, never on noise (pid, timestamp, session
token) the normalizer was written to remove.
"""

from __future__ import annotations

import re

WORKER_OUTPUT_SEP = " Worker's last output: "  # dead-worker error text: our words, then the worker's

# Crash text always starts with the dispatcher's death clause; nothing else
# in the stored error grammar does.
_CRASH_HEAD = re.compile(r"\Apid \d+ ")
# The owner note is the trailing bracket group apply_attempt_note splices
# immediately before the separator ("...] Worker's last output: ...").
_WRAPPER_NOTE = re.compile(r"\A(?P<death>.*?)(?:\s*\[(?P<note>[^][]*)\])?\Z", re.DOTALL)
# Worker tails embed rotating per-session tokens ("Session: local-<hex>",
# real samples carry two per tail). A run identifier is not a cause.
_SESSION_TOKEN = re.compile(r"\blocal-[0-9a-f]{6,}\b")

_TAIL_LIMIT = 80      # the old whole-message window, now spent on the tail
_WRAPPER_LIMIT = 100  # death clause; the spliced note has its own cap


def split_worker_error(error_text: str) -> tuple[str, str]:
    """Split crash text into ``(wrapper, worker's tail)``.

    Non-crash grammar returns ``("", error_text)`` so callers keep the
    plain first-80 rule for it.
    """
    head, sep, output = error_text.partition(WORKER_OUTPUT_SEP)
    if not sep or not _CRASH_HEAD.match(head):
        return "", error_text
    if len(output) >= 2 and output[0] in "'\"" and output[-1] == output[0]:
        output = output[1:-1]  # the repr() quotes from the tail append
    return head, output


def _normalized(chunk: str, limit: int) -> str:
    # NORMALIZE FIRST, TRUNCATE SECOND (review round-2 finding 1). Real
    # worker tails open with ``Session: local-<64 hex>`` — 79 characters.
    # Cutting to ``limit`` before substituting spent the whole window on
    # the token and hid the cause again: 14 live cards with different
    # causes collapsed to one key. The window must be spent on signal.
    fp = re.sub(r"\bpid \d+\b", "pid N", chunk)
    fp = re.sub(r"\b\d{10,}\b", "<TS>", fp)
    fp = _SESSION_TOKEN.sub("<session>", fp)
    return fp.lower().strip()[:limit]


def _wrapper_parts(wrapper: str) -> tuple[str, str]:
    """Split a wrapper into ``(death clause, spliced owner note or '')``."""
    parts = _WRAPPER_NOTE.match(wrapper)
    if parts is None:  # unreachable: ``death`` matches any string
        return wrapper, ""
    return parts["death"], parts["note"] or ""


# --- gateway admission/drain-window classifier (t_f686a76e; admission scope t_517e3b60) ---------
# While the gateway drains or restarts for an update, workers die in flight
# (rc=130 with the owner's ``[owner admission settled interrupted]`` receipt)
# or their admission is refused (``Kanban owner refused: Kanban owner silent
# for 190s: Gateway draining: not_ready`` / ``Gateway starting: deadline``).
# None of it is the card's fault. What this classifier decides is GUARD
# questions only: does an admission-stamped ``last_failure_error`` outrank the
# blocker_auth regex (the 2026-11-20 restart wave mislabeled exactly this and
# held ready queues fleet-wide; the owner never returns provider auth codes),
# and does a kernel-written reclaim booking space on the cooldown. The
# BOOKING paths never read prose: whether a death counts is decided by exit
# codes, the host-refused-spawn exception types, and the owner's receipt
# (kanban_owner_recovery), because a worker's quoted output is the worker's
# own words and any card bug can quote it (t_de9e74d4 census; t_45b78d06's
# attach class is structural for the same reason). The t_517e3b60 wave widened
# the class past drain itself: every stamp the owner/kernel writes when the
# HOST could not place or keep the attempt — a lost execution lookup, a
# mid-boot spawn without a token, a unit-identity flap.
# NOT signatures: the ``[managed worker lost: ...]`` booking note — it names
# the recovery PATH, not a cause (the module docstring's own rule). Generic
# lost-worker deaths (stall, OOM, kill) must keep charging the breaker; the
# drain-window ones already carry a host signature or a client refusal verb.
_DRAIN_WRAPPER_SIGNATURES = (
    "gateway draining",                      # Gateway draining: update_paused / not_ready
    "gateway starting",                      # Gateway starting: deadline
    "owner admission settled interrupted",   # owner's restart receipt, spliced as note
    "kanban execution unknown",              # owner's execution lookup failed (12-worker wave)
    "service_identity_unverified",           # unit-identity flap makes the owner unreachable
    "missing_gateway_token",                 # mid-boot spawn: no token to attach with
)
# A worker tail qualifies ONLY on the gateway client's own refusal verbs. The
# tail is the worker's own words: a card whose work is quoting drain logs must
# not be able to launder its real crash into infrastructure.
_DRAIN_TAIL_SIGNATURES = ("kanban owner refused", "kanban owner silent")


def is_drain_window_error(error_text: str) -> bool:
    """True when a dead-worker booking says the gateway/host closed the road,
    not that the card failed. See the signatures above for who writes what:
    wrapper evidence (death clause, spliced owner note) and headless
    spawn/admission refusals match on any signature; the worker's tail must
    carry the client's refusal verbs.
    """
    wrapper, tail = split_worker_error(error_text)
    if not wrapper:
        low = error_text.lower()
        return any(s in low for s in _DRAIN_WRAPPER_SIGNATURES + _DRAIN_TAIL_SIGNATURES)
    death, note = _wrapper_parts(wrapper)
    low = f"{death} {note}".lower()
    if any(s in low for s in _DRAIN_WRAPPER_SIGNATURES):
        return True
    tail_low = tail.lower()
    return any(s in tail_low for s in _DRAIN_TAIL_SIGNATURES)


def error_fingerprint(error_text: str) -> str:
    """Normalize an error message (strip PIDs, timestamps, session tokens)
    so same-root-cause errors group; see module docstring for the grammar.
    """
    wrapper, tail = split_worker_error(error_text)
    if not wrapper:
        return _normalized(error_text, _TAIL_LIMIT)
    death, note = _wrapper_parts(wrapper)
    return (f"{_normalized(death, _WRAPPER_LIMIT)}"
            f" | {(_normalized(note, _WRAPPER_LIMIT) or '-')}"
            f" | {_normalized(tail, _TAIL_LIMIT)}")
