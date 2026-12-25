"""Reader streaming and incremental UTF-8 chunk decoding (split of t_1d91de9b)."""

import subprocess
from unittest.mock import MagicMock

from tests.tools.test_process_registry._helpers import _make_session

def test_request_close_terminal_invokes_sink_without_killing(registry):
    """With a sink wired, close routes (session, process_id) to the UI and leaves
    the process running — close is a view drop, not a kill."""
    s = _make_session(sid="proc_close_live")
    registry._running[s.id] = s
    calls = []
    registry.on_close = lambda session, pid: calls.append((session, pid))

    result = registry.request_close_terminal(s.id)

    assert result["status"] == "ok"
    assert result["closed"] == "proc_close_live"
    assert calls == [(s, "proc_close_live")]
    # Still tracked as running — closing the tab must not reap the process.
    assert s.id in registry._running


def test_reader_loop_streams_incremental_chunks_from_read1(registry, monkeypatch):
    """Local reader must emit live chunks, not one EOF burst.

    Regression for desktop agent terminals: ``stdout.read(4096)`` can buffer
    until process exit for small periodic output. ``buffer.read1(4096)`` should
    surface each chunk as it arrives.
    """

    class _FakeBuffer:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        def read1(self, _n):
            if self._chunks:
                return self._chunks.pop(0)
            return b""

    class _FakeStdout:
        def __init__(self, chunks):
            self.buffer = _FakeBuffer(chunks)

    class _FakeProcess:
        def __init__(self, chunks):
            self.stdout = _FakeStdout(chunks)
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

    session = _make_session(sid="proc_reader_live")
    session.process = _FakeProcess([b"tick 1\n", b"tick 2\n", b"tick 3\n", b""])
    emitted = []
    moved = []

    monkeypatch.setattr(registry, "_check_watch_patterns", lambda _s, _c: None)
    monkeypatch.setattr(registry, "_emit_output", lambda _s, chunk: emitted.append(chunk))
    monkeypatch.setattr(registry, "_move_to_finished", lambda _s: moved.append(_s.id))

    registry._reader_loop(session)

    assert emitted == ["tick 1\n", "tick 2\n", "tick 3\n"]
    assert session.output_buffer == "tick 1\ntick 2\ntick 3\n"
    assert session.exited is True
    assert session.exit_code == 0
    assert moved == ["proc_reader_live"]


def test_reader_waits_past_early_stdout_eof_before_publishing_completion(registry, monkeypatch):
    """Closing stdout is not process completion; the reader must still reap the child."""

    class _EarlyEofStdout:
        def read(self, _n):
            return ""

    class _StillRunningProcess:
        stdout = _EarlyEofStdout()
        returncode = None

        def wait(self, timeout=None):
            # A bounded wait expires: the child outlives its stdout by more than the old 5 s cap.
            if timeout is not None:
                raise subprocess.TimeoutExpired("render", timeout)
            self.returncode = 0
            return 0

    session = _make_session(sid="proc_early_eof")
    session.process = _StillRunningProcess()
    monkeypatch.setattr(registry, "_move_to_finished", lambda _s: None)

    registry._reader_loop(session)

    assert session.exited is True
    assert session.exit_code == 0


def test_failed_reader_wait_does_not_publish_false_completion(registry, monkeypatch):
    """A failed reap must leave the session running for later reconciliation."""
    session = _make_session(sid="proc_wait_failed")
    moved = []
    monkeypatch.setattr(registry, "_move_to_finished", lambda _s: moved.append(_s.id))

    registry._finish_reader(
        session,
        MagicMock(decode=MagicMock(return_value="")),
        lambda _text: None,
        "Process",
        MagicMock(side_effect=OSError("wait failed")),
        lambda: None,
    )

    assert session.exited is False
    assert moved == []


def test_failed_reader_wait_still_records_known_exit_status(registry, monkeypatch):
    """A PTY child reaped by isalive() has its status; a raising wait must not lose it."""
    session = _make_session(sid="proc_pty_wait_failed")
    moved = []
    monkeypatch.setattr(registry, "_move_to_finished", lambda _s: moved.append(_s.id))

    registry._finish_reader(
        session,
        MagicMock(decode=MagicMock(return_value="")),
        lambda _text: None,
        "PTY",
        MagicMock(side_effect=OSError("waitpid ECHILD")),
        lambda: 9,
    )

    assert session.exited is True
    assert session.exit_code == 9
    assert moved == [session.id]


# =========================================================================
# Incremental UTF-8 decoding across chunk boundaries
# (ported from openclaw/openclaw#112325)
# =========================================================================


class _FakeChunkBuffer:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def read1(self, _n):
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class _FakeChunkStdout:
    def __init__(self, chunks):
        self.buffer = _FakeChunkBuffer(chunks)


class _FakeChunkProcess:
    def __init__(self, chunks):
        self.stdout = _FakeChunkStdout(chunks)
        self.returncode = 0

    def wait(self, timeout=None):
        return 0


def _run_reader(registry, monkeypatch, chunks, sid="proc_utf8"):
    session = _make_session(sid=sid)
    session.process = _FakeChunkProcess(chunks)
    monkeypatch.setattr(registry, "_check_watch_patterns", lambda _s, _c: None)
    monkeypatch.setattr(registry, "_emit_output", lambda _s, _c: None)
    monkeypatch.setattr(registry, "_move_to_finished", lambda _s: None)
    registry._reader_loop(session)
    return session


def test_reader_loop_reassembles_multibyte_char_split_across_chunks(registry, monkeypatch):
    """A UTF-8 char split across two read1() chunks must not become U+FFFD.

    Before the incremental decoder, each chunk was decoded statelessly with
    ``errors="replace"``, so ``é`` (0xC3 0xA9) straddling a 4096-byte read
    boundary decoded as two replacement characters.
    """
    session = _run_reader(registry, monkeypatch, [b"caf\xc3", b"\xa9 ok\n"])
    assert session.output_buffer == "café ok\n"
    assert "\ufffd" not in session.output_buffer


def test_reader_loop_strips_shell_noise_split_across_reads(registry, monkeypatch):
    """``bash -lic`` without a tty writes its two startup warnings in two separate write() calls.
    A reader that wakes between them (loaded CI) must still drop the second line: it leaked as the
    process's only "output", so the dock painted ``last: bash: no job control...`` instead of
    ``starting`` and probes waiting on any output woke before the real writer had printed."""
    session = _run_reader(registry, monkeypatch, [
        b"bash: cannot set terminal process group (7): Inappropriate ioctl for device\n",
        b"bash: no job control in this shell\n",
        b"real output\n",
        b"bash: no job control in this shell\n",  # after real output it is the process's own text
    ])
    assert session.output_buffer == "real output\nbash: no job control in this shell\n"



def test_reader_loop_flushes_truncated_multibyte_tail_at_eof(registry, monkeypatch):
    """A sequence truncated by process exit flushes as a single U+FFFD."""
    session = _run_reader(registry, monkeypatch, [b"ok \xe2\x82"])
    assert session.output_buffer == "ok \ufffd"


def test_reader_loop_still_replaces_genuinely_invalid_bytes(registry, monkeypatch):
    """Truly invalid bytes keep the errors="replace" behavior."""
    session = _run_reader(registry, monkeypatch, [b"ok\xffdone\n"])
    assert session.output_buffer == "ok\ufffddone\n"


def test_pty_reader_loop_reassembles_multibyte_char_split_across_chunks(registry, monkeypatch):
    """The PTY reader gets the same incremental-decode treatment."""

    class _FakePty:
        def __init__(self, chunks):
            self._chunks = list(chunks)
            self.exitstatus = 0

        def isalive(self):
            return bool(self._chunks)

        def read(self, _n):
            if self._chunks:
                return self._chunks.pop(0)
            raise EOFError

        def wait(self):
            return 0

    session = _make_session(sid="proc_pty_utf8")
    session._pty = _FakePty([b"caf\xc3", b"\xa9\n"])
    monkeypatch.setattr(registry, "_check_watch_patterns", lambda _s, _c: None)
    monkeypatch.setattr(registry, "_emit_output", lambda _s, _c: None)
    monkeypatch.setattr(registry, "_move_to_finished", lambda _s: None)

    registry._pty_reader_loop(session)

    assert session.output_buffer == "café\n"
    assert "\ufffd" not in session.output_buffer
