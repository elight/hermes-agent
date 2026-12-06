"""One shared clock for observed event-loop stalls; reapers hold their hand until it recovers.

A >10 s loop stall (a GIL storm, a ``gc.collect``/``malloc_trim`` release under memory pressure)
delays ws writes past their deadline and clients drop in bursts — measured 2026-12-06 06:20:50
(``ws write slow (loop stalled >10.0s)``), followed within two minutes by a dozen Kanban card
attempts settled as failures. If reap/interrupt decisions resume the moment the loop recovers, they
are taken on state the STALE LOOP invalidated (client activity clocks frozen, sockets half-dead),
and they kill healthy work whose only crime was outliving the stall (t_a2028186).

A stall is noted wherever it is actually observed (``tui_gateway.ws``'s write-deadline branch — the
same condition ``scripts/iso-certify.py`` counts); consumers that end or interrupt other parties'
work consult it before deciding and defer until the loop has gone a full window without a stall.
Cheap by design: one monotonic float per observed stall, one subtraction per consult. Leaf module
by design: the tui world, the gateway world, and tests all import it without pulling package init.
"""

import contextlib
import time

# How long the loop must stay stall-free before reap/interrupt decisions resume. Longer than the
# ws write deadline (10 s) plus the tail of a multi-GB ``gc.collect``/``malloc_trim`` storm (20-50 s
# measured, tui_gateway/session_lifecycle.py's #58576 note); an orphan's grace timer keeps re-arming
# meanwhile, so the cost of the window is a late interrupt of a truly wedged turn, never a leak.
POST_STALL_GRACE_S = 60.0

# ``time.monotonic()`` of the most recent observed stall; 0.0 = none observed since boot. A float
# store is atomic under the GIL — no lock: writers race only with themselves, and a lost update
# between two stalls notes a slightly older time, which is conservative in the wrong direction by
# microseconds.
_last_stall = 0.0


def note_loop_stall() -> None:
    """Record that the event loop missed a deadline now (called from the observing site)."""
    global _last_stall
    _last_stall = time.monotonic()


def seconds_since_stall() -> float:
    """Seconds since the last noted stall; ``inf`` when none was ever observed."""
    last = _last_stall
    return time.monotonic() - last if last else float("inf")


def post_stall_grace_s() -> float:
    """The recovery window decisions wait out; config.yaml ``gateway.post_stall_grace_s`` overrides
    (0 disables, restoring pre-window behaviour). Read per call so an operator can retune without a
    rebuild; the lazy config import keeps this module a leaf (import-time it touches stdlib only)."""
    raw = None
    with contextlib.suppress(Exception):
        from hermes_cli.config import load_config_readonly
        raw = (load_config_readonly().get("gateway") or {}).get("post_stall_grace_s")
    with contextlib.suppress(ValueError, TypeError):
        return max(0.0, float(raw) if raw is not None else POST_STALL_GRACE_S)
    return POST_STALL_GRACE_S


def in_post_stall_window() -> bool:
    """True while the loop is still recovering: any decision that ends or interrupts other
    parties' work must wait out the window instead (re-arm, do not decide)."""
    return seconds_since_stall() < post_stall_grace_s()
