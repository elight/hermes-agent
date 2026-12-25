"""Bounded ``input()`` for ``hermes update`` — a run holding the fleet fence never parks on a prompt.

While ``hermes update`` holds its marker plus the checkout flock the fence is FLEET-WIDE:
``gateway_runtime._update_fenced()`` is True, ``_fenced_verdict()`` answers
``GatewayDiscovery("draining", reason_code="update_paused")``, and every cron run and every kanban
worker admission in the install is refused. Measured 2026-11-12: a *no-op* update held that fence for
12 h 04 m — 11 h 59 m 58 s of it parked in a bare ``input()`` at ``Restore local changes now? [Y/n]``
(``update_cmd_stash._confirm_restore``) — and 82 scheduled executions were declined in the window. A
non-gateway run also ignores SIGHUP (``main_dashboard._install_hangup_protection``), so abandoning the
terminal could not end the wait, and nothing logged it. ``--gateway`` bounds its relayed prompts at
300 s (``update_cmd._gateway_prompt``); the local prompts had no bound at all.

WHY THE BUILTIN AND NOT ``sys.stdin``. Every prompt this bounds is gated on being at a real terminal
(``update_cmd.py``'s ``prompt_for_restore``, ``update_cmd_config._ask_configure_new_options``,
``update_cmd_git._offer_upstream_remote``, and the deploy line's ``_ask_keep_local_changes``), and on
a real terminal CPython's ``input()`` does not read ``sys.stdin``: ``builtin_input_impl``
(``Python/bltinmodule.c``) checks that ``sys.stdin``/``sys.stdout`` are descriptors 0 and 1 and both
ttys, and then waits in ``PyOS_Readline`` on the C-level stream. A wrapper installed on ``sys.stdin``
is therefore skipped by exactly the runs that fence us (measured on a pty: an unanswered prompt
outlived its deadline through the wrapper and returned on time once the wrapper's ``fileno()`` was
hidden). So this module replaces the ``input`` *builtin* for the run: the replacement is the code
that waits, no prompt can route around it, and a prompt a later revision adds is bounded without
anyone editing its call site — the fail-safe polarity for a property whose failure mode is a fleet
outage. ``sys.stdin`` is left alone, so readers that must keep working keep working (see WHAT THIS
DOES NOT BOUND).

HOW THE WAIT WAITS. ``select()`` on the stdin descriptor with a deadline, then one ``os.read(fd, 1)``
per byte. There is no reader thread: bytes are taken only when the descriptor says one is there, so
nothing outlives the prompt that asked and steals the next reader's typing (a background
``readline()`` does — measured: the line after an answered prompt reached the dead thread 9 times in
11 runs and wedged a ``select``-then-read reader twice). One byte at a time also means we never take
past the newline this prompt asked for. The read matches the builtin's measured contract: a line
ends at ``\\n``, and also at ``\\r`` only when fd 0 is a tty (on a pipe the builtin keeps ``\\r`` as
content — ``input()`` given ``a\\rb\\r`` returns it whole); a closed stream mid-line returns what
arrived before it; the prompt goes to ``sys.stdout`` (the builtin writes it there for every stream
shape tested: pipe/pipe, tty/file, tty/tty). Cost of replacing the builtin: GNU-readline niceties
(history, arrow-key recall) are gone at update prompts — canonical-mode echo and erase still work,
and these prompts take one letter.

THE DEADLINE. At it the prompt gets ``EOFError``, which each of these prompts already treats as its
non-destructive default (keep the stashed changes, skip the restore, decline the wizard), and the run
retires its stdin: every later prompt answers EOF at once, so one run extends the fence by at most
one deadline however many prompts follow it. A closed stream is *not* a deadline — it raises
``EOFError`` without retiring the run, exactly as an unplugged terminal does today. Everything the
user is told while waiting — the deadline on the prompt, a ``⏳ still waiting on stdin (…s)`` line
each minute, the ``⏱`` line when it gives up — goes to ``sys.stdout``, which the update mirrors into
``<root>/logs/update.log``, so the wait is observable from outside the run while it holds the fence.

WHAT THIS DOES NOT BOUND. Windows: ``select`` cannot wait on a console descriptor, and an
install that turns every read into ``EOFError`` would silently decline every prompt a Windows
human is typing at — the bound is simply not installed there (``install_prompt_bound`` returns
before touching the builtin), Windows runs keep today's unbounded ``input()``, and that share of
the fence is t_f7ffd903's ceiling. ``select`` cannot see bytes an earlier reader already pulled into
``sys.stdin``'s buffer, so an answer consumed ahead of a prompt would look like silence and expire;
inside the update run nothing else reads ``sys.stdin`` before these prompts, and on a tty the
builtin never buffered into it either. Readers that do not go through ``input()`` are untouched by
design: the config migration's ``prompt_toolkit`` ``line_input`` and ``getpass`` read descriptor 0
or ``/dev/tty`` directly, and ``secret_prompt.masked_secret_prompt`` reads ``sys.stdin.read(1)`` in
raw mode — bounding that last one by wrapping the stream broke it (the wrapper waited for a line
that raw mode never sends), which is why the stream stays as it is. Those readers are reachable only
after a human has answered this run's bounded "configure them now?" with "y"; the absolute fence
ceiling and the watchdog that enforces it are t_f7ffd903 and t_d546620e.
"""

from __future__ import annotations

import builtins
import os
import select
import sys
import time

# A quarter-hour is 3x the ``--gateway`` relay bound: reading a stashed diff at a keyboard is not a
# messenger round trip, and 15 minutes stays under the ops threshold for a suspect fence.
PROMPT_TIMEOUT_SECONDS = 900.0
NOTICE_INTERVAL_SECONDS = 60.0
_SELECT_SLICE_SECONDS = 1.0  # one wake-up per second while waiting: cheap, and the notices ride on it

_monotonic = time.monotonic
_UNBOUND_INPUT = builtins.input  # the real builtin, captured before any install replaces it


def _duration(seconds: float) -> str:
    minutes, rest = divmod(int(seconds), 60)
    if not minutes:
        return f"{rest}s"
    return f"{minutes}m" if not rest else f"{minutes}m{rest:02d}s"


def _stdin_fd() -> int | None:
    """This run's stdin descriptor, or None when stdin is not a real stream (in-process harnesses)."""
    try:
        return sys.stdin.fileno()
    except (AttributeError, ValueError, OSError):
        return None


def _write(text: str) -> None:
    print(text, end="", file=sys.stdout, flush=True)


def _say(line: str) -> None:
    # Live ``sys.stdout``: under the update's mirror this lands in <root>/logs/update.log as printed.
    print(line, file=sys.stdout, flush=True)


def _readable(fd: int, timeout: float) -> bool:
    """True when a byte can be read from *fd* within *timeout*. A dead descriptor means nothing
    will ever arrive, which is the prompt's EOF path, not a crash."""
    try:
        return bool(select.select([fd], [], [], timeout)[0])
    except (OSError, ValueError):
        raise EOFError("stdin is not readable") from None


def _read_byte(fd: int) -> bytes:
    """One byte from *fd*; ``b""`` at end of stream. Signal interrupts reach the caller as their own
    exception (PEP 475 re-runs the read and lets a handler's ``KeyboardInterrupt`` through), so Ctrl-C
    still cancels the update instead of being swallowed as an answer."""
    while True:
        try:
            return os.read(fd, 1)
        except InterruptedError:
            continue
        except OSError:
            raise EOFError("stdin is not readable") from None


def _decode(data: bytearray) -> str:
    # Decode with the SAME error handler stdin uses. The default POSIX stream is surrogateescape,
    # so a locale-invalid byte comes back as a lone surrogate exactly as input() returns it
    # (measured: b"\xff" -> "\udcff"), never as a UnicodeDecodeError the builtin would not raise.
    # A stream that reports no handler gets that production default; "strict" is only what a
    # stream that declares it asks for, and then it raises exactly when that stream would.
    encoding = getattr(sys.stdin, "encoding", None) or "utf-8"
    errors = getattr(sys.stdin, "errors", None) or "surrogateescape"
    return bytes(data).decode(encoding, errors)


class BoundedInput:
    """Drop-in for the ``input`` builtin during one update run: waits at most ``timeout`` per prompt.

    ``EOFError`` on a closed stream, on the deadline, and on every prompt after the deadline — the
    same exception the prompts already handle for a terminal that is not there.
    """

    def __init__(self, *, timeout: float | None = None, notice_every: float | None = None,
                 clock=_monotonic):
        self.timeout = PROMPT_TIMEOUT_SECONDS if timeout is None else float(timeout)
        self.notice_every = NOTICE_INTERVAL_SECONDS if notice_every is None else float(notice_every)
        self._clock = clock
        self.expired = False  # one deadline per run, however many prompts follow it

    def __call__(self, prompt: str = "") -> str:
        fd = _stdin_fd()
        if fd is None:
            return _UNBOUND_INPUT(prompt)  # nothing to select on: leave this prompt unbounded
        if prompt:
            _write(prompt)  # input() prints the prompt without a newline; the mirror logs it
        return self._read_line(fd)

    def _read_line(self, fd: int) -> str:
        if self.expired:
            raise EOFError("this update run already stopped waiting on stdin")
        started = self._clock()
        deadline = started + self.timeout
        notice_at = started + self.notice_every
        _say(f"  (Waiting up to {_duration(self.timeout)} for an answer — this update holds the "
             f"install's update lock until the run ends.)")
        line = bytearray()
        carriage_returns_end_lines = os.isatty(fd)  # the builtin keeps \r as content on a pipe
        while True:
            now = self._clock()
            if now >= deadline:
                self.expired = True
                _say(f"  ⏱ No answer after {int(self.timeout)}s — continuing with this prompt's "
                     f"default, and this run will not wait on stdin again.")
                raise EOFError("no answer before the deadline")
            if now >= notice_at:
                _say(f"  ⏳ still waiting on stdin ({int(now - started)}s of {int(self.timeout)}s) "
                     f"— no answer yet")
                notice_at += self.notice_every
            if not _readable(fd, min(_SELECT_SLICE_SECONDS, max(deadline - now, 0.0))):
                continue
            byte = _read_byte(fd)
            if byte == b"":  # closed stream: what arrived before it is the answer, as input() returns
                if line:
                    return _decode(line)
                raise EOFError("stdin closed")
            if byte == b"\n" or (carriage_returns_end_lines and byte == b"\r"):
                return _decode(line)
            line += byte


def install_prompt_bound(*, timeout: float | None = None, notice_every: float | None = None):
    """Bound this run's prompts; return the value for :func:`restore_prompt_bound`.

    Reads the module's deadline constants at call time, so a test (or a future config knob) can lower
    them for one run without patching the call sites. Non-POSIX hosts are left unbounded: see
    WHAT THIS DOES NOT BOUND.
    """
    previous = builtins.input
    if os.name != "posix":
        return previous
    builtins.input = BoundedInput(timeout=timeout, notice_every=notice_every)
    return previous


def restore_prompt_bound(previous) -> None:
    """Put the ``input`` builtin back; the bound is per-run and is never left installed."""
    if previous is not None:
        builtins.input = previous
