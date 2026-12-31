"""Thread tripwire: fail the test file that leaves ``asyncio_*`` executor threads behind.

Background (t_dd537189): per-test event loops whose default executor is never
shut down keep their ``asyncio_*`` ``asyncio.to_thread`` workers parked for the
rest of the pytest process — a green single file leaked 18/18 of its loops
(17 live ``asyncio_*`` workers at session end), and a whole-directory run
accumulated ~50 live threads / ~290 fds and ~1.7 GiB RSS before the gate died.
The accumulation is invisible — the tests themselves pass — until the process
OOMs. This guard turns it into a red ERROR at the first offending file.

Installed by ``tests/conftest.py`` as a module-scoped autouse fixture: the
count runs when the module finishes, which is exactly when every per-test loop
must already have been reclaimed (``GatewayOwner.close()``,
``_ensure_current_event_loop`` teardown). Threads named ``asyncio_<n>`` are the
default executors' workers; a live loop that is still in use may own some, so
a small headroom is tolerated before the trip.
"""
from __future__ import annotations

import os
import threading
import time

#: Live ``asyncio_*`` threads tolerated at a module boundary. Healthy modules
#: leave 0–4 (workers of a loop still in use); the measured leak run crossed
#: 42 by mid-suite. High enough to spare a legitimately busy file, low enough
#: to catch accumulation within a handful of files.
DEFAULT_LIMIT = 24
ENV_LIMIT = "HERMES_ASYNCIO_THREAD_LIMIT"
ENV_DISABLE = "HERMES_ASYNCIO_THREAD_TRIPWIRE"

#: ``loop.close()`` releases executor workers without waiting; give a freed
#: worker a moment to park out of existence before counting.
_DRAIN_GRACE_S = 2.0
_POLL_S = 0.1


def live_asyncio_threads() -> list[threading.Thread]:
    """Live threads whose name is the default executor's ``asyncio_<n>`` pattern."""
    return [t for t in threading.enumerate() if t.name.startswith("asyncio_") and t.is_alive()]


def limit() -> int:
    raw = os.environ.get(ENV_LIMIT, "").strip()
    return int(raw) if raw.isdigit() else DEFAULT_LIMIT


def disabled() -> bool:
    return os.environ.get(ENV_DISABLE, "").strip() == "0"


def check(module_name: str) -> str | None:
    """Return a failure message when the module boundary is over the limit, else ``None``.

    ``module_name`` names the offending file in the message; the caller raises.
    """
    if disabled():
        return None
    deadline = time.monotonic() + _DRAIN_GRACE_S
    live = live_asyncio_threads()
    while len(live) > limit() and time.monotonic() < deadline:
        for thread in live:
            # Joining a worker that is never going to exit is just the grace
            # wait, so the deadline is re-checked per thread: a big leak must
            # not cost the whole file ``len(live) * _POLL_S`` before it fails.
            thread.join(_POLL_S)
            if time.monotonic() >= deadline:
                break
        live = live_asyncio_threads()
    if len(live) <= limit():
        return None
    names = sorted(t.name for t in live)[:12]
    return (
        f"TEST BUG: {len(live)} asyncio_* executor threads survived {module_name} "
        f"(limit {limit()}). A per-test event loop abandoned without "
        f"shutdown_default_executor() parks its to_thread workers for the whole "
        f"run (t_dd537189: GB-scale accumulation). Close the loop's owner at "
        f"teardown. Threads: {names}"
    )
