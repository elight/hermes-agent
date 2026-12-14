"""Plain shared callables for the process-registry test package (t_1d91de9b).

Not fixtures: test bodies call these directly, so they live here and are
imported explicitly. NOTE: ``_wait_until`` (5.0s timeout / 0.05s poll)
deliberately differs from ``tests.waiting.wait_until`` (10.0s / 0.01s);
do not swap them (t_10dffc0c ruling R2).
"""

import time

from terminal_backends.process_registry import ProcessSession

def _make_session(
    sid="proc_test123",
    command="echo hello",
    task_id="t1",
    exited=False,
    exit_code=None,
    output="",
    started_at=None,
) -> ProcessSession:
    """Helper to create a ProcessSession for testing."""
    s = ProcessSession(
        id=sid,
        command=command,
        task_id=task_id,
        started_at=started_at or time.time(),
        exited=exited,
        exit_code=exit_code,
        output_buffer=output,
    )
    return s


def _wait_until(predicate, timeout: float = 5.0, interval: float = 0.05) -> bool:
    """Poll a predicate until it returns truthy or the timeout elapses."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False
