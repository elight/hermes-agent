"""The updater's interactive prompts must not outlive their deadline (2026-11-12 fleet fence).

While ``hermes update`` holds its marker + checkout flock the fence is fleet-wide: for every profile
in the install ``gateway_runtime._update_fenced()`` is True and ``_fenced_verdict()`` answers
``draining/update_paused``, so every cron run and every kanban worker admission is refused. A
non-gateway run also ignores SIGHUP (``main_dashboard._install_hangup_protection``), so abandoning
the terminal cannot end that fence.

Measured: on 2026-11-12 one *no-op* update (``pre_update.sha == post_update.sha``) held the lock for
12 h 04 m — 11 h 59 m 58 s of it parked in a bare ``input()`` at ``Restore local changes now? [Y/n]``
(``update_cmd_stash._confirm_restore``; its ``--gateway`` sibling ``update_cmd._gateway_prompt`` is
bounded at 300 s). 82 cron executions were declined in that window.

``hermes_cli.update_cmd_wait`` bounds the run's ``input`` builtin with ``select()`` on the stdin
descriptor. The decisive tests here run a real ``python`` child on a real pty — fd 0 and fd 1 both
ttys, the shape on which CPython's builtin reads the C-level stream and ignores any ``sys.stdin``
wrapper, and the shape on which these prompts' isatty gates actually open (round 1's bound covered
zero real cases; a faked tty stream is not evidence here). Short deadlines (2-8 s) with generous
``wait_until`` budgets: lower-bound assertions are ≥ 2 s, sync is event-based on what the child
prints, never on sleeps.
"""

from __future__ import annotations

import builtins
import io
import json
import os
import pty
import select
import sys
import time
from pathlib import Path

import pytest

from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")  # pty + termios are the whole point of this file

REPO_ROOT = Path(__file__).resolve().parents[2]

# Runs as a fresh python child with fds 0/1/2 on a pty: the incident's real shape. The bound is
# installed the way the production update installs it (inside _install_hangup_protection); only the
# constants are lowered first, and no prompt call site is patched.
_DRIVER = '''
import builtins, json, os, sys, traceback
from pathlib import Path

root = os.environ["_UPD_REPO"]
sys.path.insert(0, root)
arm = os.environ["_UPD_ARM"]
final = {"arm": arm}


def report():
    with open(os.environ["_UPD_RESULT"], "w") as fh:
        json.dump(final, fh)


try:
    from hermes_cli import main_dashboard, update_cmd_stash
    from hermes_cli import update_cmd_wait as bounded
except ImportError as exc:  # pre-fix revision: no bound to install. The arm still runs, so an
    # unanswered prompt here shows up as the incident's parked prompt, not as an import error.
    bounded = None
    final["import_error"] = repr(exc)
if bounded is not None:
    bounded.PROMPT_TIMEOUT_SECONDS = float(os.environ["_UPD_TIMEOUT"])
    bounded.NOTICE_INTERVAL_SECONDS = float(os.environ["_UPD_NOTICE"])

real_input = builtins.input
state = main_dashboard._install_hangup_protection()
final["installed_bounded"] = bounded is not None and isinstance(builtins.input, bounded.BoundedInput)


def run_bounded_input():
    return input()  # the builtin, at an unpatched call site


def collect_secret():
    from hermes_cli import secret_prompt
    return secret_prompt.masked_secret_prompt("Secret> ")


try:
    if arm == "unanswered":
        print("PARK", flush=True)  # about to wait; nobody will ever type
        final["restore"] = update_cmd_stash._confirm_restore("stash@{0}", None)
    elif arm == "typed":
        final["answers"] = []
        for i in range(3):
            print("READY%d" % i, flush=True)
            final["answers"].append(update_cmd_stash._confirm_restore("stash@{0}", None))
    elif arm == "secret":
        print("READY", flush=True)
        final["secret"] = collect_secret()
    elif arm == "prompts":
        from hermes_cli import update_cmd_config, update_cmd_git
        print("PARK", flush=True)  # config prompt waits its deadline; upstream sees the retired run
        final["config"] = update_cmd_config._ask_configure_new_options(
            assume_yes=False, gateway_mode=False)
        final["upstream"] = update_cmd_git._offer_upstream_remote(
            ["git"], Path(os.environ["_UPD_CWD"]), assume_yes=False, input_fn=None)
    elif arm == "theft":
        if os.environ.get("_UPD_EAT") == "expire":
            try:
                run_bounded_input()
                final["first"] = "returned"
            except EOFError:
                final["first"] = "expired"
        else:
            print("READY", flush=True)
            final["first"] = run_bounded_input()
        main_dashboard._finalize_update_output(state)
        final["builtin_restored"] = builtins.input is real_input
        print("RESTORED", flush=True)  # the parent types the NEXT reader's byte only now
        final["later_byte"] = os.read(0, 1).decode()
    else:
        final["unknown_arm"] = arm
except BaseException:
    final["driver_error"] = traceback.format_exc()

main_dashboard._finalize_update_output(state)
final["builtin_restored"] = builtins.input is real_input
final["ok"] = True
report()
'''


class PtyRun:
    """One python child with fds 0/1/2 on a real pty; the parent drives it through the master."""

    def __init__(self, master: int, pid: int, result_path: Path, home: Path):
        self.master = master
        self.pid = pid
        self.result_path = result_path
        self.home = home
        self.screen = ""
        self._exited = False
        self._eof = False

    def pump(self) -> None:
        while True:
            ready, _, _ = select.select([self.master], [], [], 0)
            if not ready:
                return
            try:
                chunk = os.read(self.master, 65536)
            except OSError:  # EIO once the child's side of the pty is gone
                self._eof = True
                return
            if not chunk:
                self._eof = True
                return
            self.screen += chunk.decode(errors="replace")

    def _finished(self) -> bool:
        """True once the child is gone AND the master is drained — nothing new can ever arrive."""
        if not self._exited:
            try:
                self._exited = bool(os.waitpid(self.pid, os.WNOHANG)[0])
            except ChildProcessError:
                self._exited = True
        return self._exited and self._eof

    def expect(self, needle: str, timeout: float = 60.0) -> None:
        """Wait until *needle* reaches the screen — event sync on what the child actually printed.
        A child that died without printing it fails at once instead of burning the timeout."""
        def poll() -> bool:
            self.pump()
            if needle in self.screen:
                return True
            if self._finished():
                raise AssertionError(f"{needle!r} can no longer arrive: the child exited. "
                                     f"report={self.result_path.read_text() if self.result_path.exists() else None}"
                                     f"\nscreen:\n{self.screen}")
            return False

        wait_until(poll, timeout=timeout, interval=0.02, what=f"{needle!r} on the pty")

    def type_bytes(self, data: bytes) -> None:
        os.write(self.master, data)

    def result(self, timeout: float = 90.0) -> dict:
        """The child's report, taken after it exits. A child still parked in an unbounded prompt
        never reports — that timeout IS the fence defect, so the *what* says so."""
        def poll() -> bool:
            self.pump()
            if self._finished() and not self.result_path.exists():
                raise AssertionError(f"the pty child exited without writing a report.\nscreen:\n{self.screen}")
            return self._exited and self.result_path.exists()

        wait_until(poll, timeout=timeout, interval=0.05,
                   what="the pty child to report (a child still parked in an unanswered prompt "
                        f"never reports — that is the {timeout:.0f}s fence defect this test bounds)")
        return json.loads(self.result_path.read_text())

    def close(self) -> None:
        try:
            os.kill(self.pid, 9)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            os.waitpid(self.pid, 0)
        except ChildProcessError:
            pass
        os.close(self.master)


@pytest.fixture
def pty_run(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    driver = tmp_path / "driver.py"
    driver.write_text(_DRIVER, encoding="utf-8")
    runs: list[PtyRun] = []

    def _spawn(arm: str, *, timeout: str = "3.0", notice: str = "1.0",
               eat: str | None = None, cwd: Path | None = None) -> PtyRun:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"),
            "HOME": str(tmp_path), "HERMES_HOME": str(home), "TZ": "UTC", "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "_UPD_ARM": arm, "_UPD_TIMEOUT": timeout, "_UPD_NOTICE": notice,
            "_UPD_RESULT": str(tmp_path / f"result-{arm}-{eat or 'x'}.json"),
            "_UPD_REPO": str(REPO_ROOT),
        }
        if eat:
            env["_UPD_EAT"] = eat
        if cwd:
            env["_UPD_CWD"] = str(cwd)
        pid, master = pty.fork()
        if pid == 0:
            try:
                os.execve(sys.executable, [sys.executable, "-B", str(driver)], env)
            finally:
                os._exit(127)
        run = PtyRun(master, pid, Path(env["_UPD_RESULT"]), home)
        runs.append(run)
        return run

    yield _spawn
    for run in runs:
        run.close()


def _assert_bound_installed(report: dict) -> None:
    """A child that could not install the bound (the pre-fix revision) fails with the import error."""
    assert "import_error" not in report, f"no bound to install at this revision: {report['import_error']}"
    assert "driver_error" not in report, report.get("driver_error")
    assert report.get("installed_bounded") is True, report


class _PipeStdin:
    """A faithful non-tty stdin: a real descriptor with nothing buffered behind it (the builtin's
    own view of a pipe), so ``select`` on the fd sees exactly what has been written."""

    def __init__(self, fd: int):
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    @property
    def encoding(self) -> str:
        return "utf-8"


@pytest.fixture
def pipe_stdin(monkeypatch):
    """Point ``sys.stdin`` at a fresh pipe. Returns a writer: call it with the bytes the stream
    carries and whether the write end then closes (stream closed) or stays open (a terminal that
    will never answer)."""
    open_writers: list[int] = []

    def _drive(data: bytes | None, *, close_writer: bool = False) -> int:
        read_fd, write_fd = os.pipe()
        if data:
            os.write(write_fd, data)
        if close_writer:
            os.close(write_fd)
        else:
            open_writers.append(write_fd)  # open writer == silence, not EOF
        monkeypatch.setattr(sys, "stdin", _PipeStdin(read_fd))
        return read_fd

    yield _drive
    for fd in open_writers:
        try:
            os.close(fd)
        except OSError:
            pass


# ---------------------------------------------------------------------------------------------
# The real terminal (fd 0 and fd 1 are ttys). Round 1's bound died here; these are the tests.
# ---------------------------------------------------------------------------------------------

def test_unanswered_prompt_on_a_real_terminal_times_out_with_notices(pty_run):
    """Nobody types on the pty: the restore prompt resolves to its safe default within its
    deadline, announces the wait on the screen, and the wait is visible in update.log."""
    run = pty_run("unanswered", timeout="3.0", notice="1.0")
    run.expect("PARK")
    report = run.result()
    _assert_bound_installed(report)
    assert report.get("ok") is True, report
    assert report.get("restore") is False  # EOF at the deadline == "skip the restore", changes intact
    assert "Restore local changes now? [Y/n]" in run.screen
    assert "Waiting up to 3s" in run.screen
    assert "still waiting on stdin" in run.screen
    assert "No answer after 3s" in run.screen
    log = (run.home / "logs" / "update.log").read_text()
    assert "Restore local changes now? [Y/n]" in log  # the prompt: the incident's last log line for 12 h
    assert "Waiting up to 3s" in log
    assert "⏳ still waiting on stdin" in log  # ... now announced, while it happens, every minute
    assert "⏱ No answer after 3s" in log


def test_typed_answers_on_a_real_terminal_resolve_exactly_as_today(pty_run):
    """The keyboard at a human's hands is unchanged: y restores, n skips, bare Enter keeps the
    prompt's local default (yes)."""
    run = pty_run("typed", timeout="30.0", notice="10.0")
    run.expect("READY0")
    run.type_bytes(b"y\n")
    run.expect("READY1")
    run.type_bytes(b"n\n")
    run.expect("READY2")
    run.type_bytes(b"\n")
    report = run.result()
    _assert_bound_installed(report)
    assert report.get("answers") == [True, False, True], report
    assert report.get("builtin_restored") is True, report


def test_masked_secret_prompt_still_returns_the_typed_key(pty_run):
    """It reads ``sys.stdin.read(1)`` in raw mode, so Enter arrives as ``\\r``: the bound must not
    touch the stream (round 1's wrapper waited for a line raw mode never sends and lost the key)."""
    run = pty_run("secret", timeout="8.0", notice="10.0")
    run.expect("READY")
    run.type_bytes(b"abc\r")
    report = run.result()
    _assert_bound_installed(report)
    assert report.get("secret") == "abc", report


def test_later_updater_prompts_decline_after_the_first_deadline(pty_run, tmp_path):
    """The isatty gates on the config and upstream prompts open for real (a pty), so they reach
    the bound: the first expires after its deadline ("n"), and the retired run declines the second
    at once instead of waiting another full deadline."""
    work = tmp_path / "repo"
    work.mkdir()
    run = pty_run("prompts", timeout="3.0", notice="10.0", cwd=work)
    run.expect("PARK")
    report = run.result()
    _assert_bound_installed(report)
    assert report.get("config") == "n", report  # wizard declined: its fd-level readers stay unreachable
    assert report.get("upstream") is False, report
    assert run.screen.count("No answer after 3s") == 1  # one deadline; the next prompt did not wait
    assert "Skipped." in run.screen


@pytest.mark.parametrize("eat", ("answer", "expire"))
def test_next_reader_of_fd_0_gets_its_byte_after_the_prompt_ends(pty_run, eat):
    """No reader may outlive its prompt: after the bounded prompt ends (answered here, expired in
    the sibling arm) and the builtin is restored, the NEXT byte typed must reach the next reader."""
    run = pty_run("theft", timeout="30.0" if eat == "answer" else "2.0", notice="10.0", eat=eat)
    if eat == "answer":
        run.expect("READY")
        run.type_bytes(b"y\n")
    run.expect("RESTORED")
    run.type_bytes(b"Z\n")  # canonical mode delivers a line on Enter; the first byte read must be Z
    report = run.result()
    _assert_bound_installed(report)
    assert report.get("first") == ("y" if eat == "answer" else "expired"), report
    assert report.get("builtin_restored") is True, report
    assert report.get("later_byte") == "Z", f"the keystroke was stolen: {report}"


# ---------------------------------------------------------------------------------------------
# The builtin's contract, pinned on a pipe (fast, in-process). Where the tty seam above cannot see.
# ---------------------------------------------------------------------------------------------

def test_bare_enter_answers_empty_string(pipe_stdin):
    pipe_stdin(b"\n")
    from hermes_cli.update_cmd_wait import BoundedInput
    assert BoundedInput(timeout=30.0)("Q> ") == ""


def test_typed_letter_returns_before_the_deadline(pipe_stdin):
    pipe_stdin(b"y\n")
    from hermes_cli.update_cmd_wait import BoundedInput
    assert BoundedInput(timeout=30.0)() == "y"


def test_partial_line_at_end_of_stream_is_the_answer_like_the_builtin(pipe_stdin):
    """``printf abc | python -c 'input()'`` returns 'abc'; the bound must not invent an EOFError."""
    pipe_stdin(b"abc", close_writer=True)
    from hermes_cli.update_cmd_wait import BoundedInput
    assert BoundedInput(timeout=30.0)() == "abc"


def test_closed_stream_is_eof_now_and_does_not_retire_the_run(pipe_stdin):
    """A closed stdin is not a deadline: EOFError today, and a later prompt may still be served."""
    pipe_stdin(b"", close_writer=True)
    from hermes_cli.update_cmd_wait import BoundedInput
    bounded = BoundedInput(timeout=30.0)
    with pytest.raises(EOFError):
        bounded()
    assert bounded.expired is False
    pipe_stdin(b"z\n")
    assert bounded() == "z"


def test_expiry_retires_the_run_and_leaves_later_bytes_unconsumed(pipe_stdin, monkeypatch):
    """One deadline per run: after an expiry every later prompt answers EOF at once — and it does
    NOT eat what the next reader will want."""
    from hermes_cli.update_cmd_wait import BoundedInput
    pipe_stdin(None)  # a stream that will never answer
    bounded = BoundedInput(timeout=2.0, notice_every=100.0)
    started = time.monotonic()
    with pytest.raises(EOFError):
        bounded()
    assert time.monotonic() - started >= 2.0  # it waited its deadline before giving up
    assert bounded.expired is True
    answer_fd, answer_write = os.pipe()
    os.write(answer_write, b"z")
    os.close(answer_write)
    monkeypatch.setattr(sys, "stdin", _PipeStdin(answer_fd))
    with pytest.raises(EOFError):
        bounded()  # retired: answers immediately
    assert os.read(answer_fd, 1) == b"z"  # and the pending byte was never consumed


def test_carriage_return_stays_content_on_a_non_tty(pipe_stdin):
    """Measured builtin behaviour (``input()`` on ``a\\rb\\r`` returns it whole): only a tty treats
    Enter's ``\\r`` as end of line."""
    pipe_stdin(b"a\rb\r", close_writer=True)
    from hermes_cli.update_cmd_wait import BoundedInput
    assert BoundedInput(timeout=30.0)() == "a\rb\r"


def test_invalid_utf8_bytes_return_surrogates_like_the_builtin(pipe_stdin):
    """Measured builtin behaviour (``printf '\\xff\\n' | python -c 'input()'`` on a default POSIX
    stdin returns ``'\\udcff'`` — surrogateescape, not an error): the bound decodes with stdin's
    error handler, so a locale-invalid byte stays garbage the prompt's own handling rejects
    instead of raising a UnicodeDecodeError the builtin would never raise."""
    pipe_stdin(b"\xff\n", close_writer=True)
    from hermes_cli.update_cmd_wait import BoundedInput
    assert BoundedInput(timeout=30.0)() == "\udcff"


def test_a_stream_that_declares_its_error_handler_is_honoured(monkeypatch):
    """Pass-through direction: a stdin that declares ``errors='strict'`` gets strict decoding —
    the UnicodeDecodeError reaches the prompt exactly when that stream's own builtin would raise
    it, not because the bound invented a policy of its own."""
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"\xff\n")
        os.close(write_fd)

        class _StrictStdin(_PipeStdin):
            @property
            def errors(self) -> str:
                return "strict"

        monkeypatch.setattr(sys, "stdin", _StrictStdin(read_fd))
        from hermes_cli.update_cmd_wait import BoundedInput
        with pytest.raises(UnicodeDecodeError):
            BoundedInput(timeout=30.0)()
    finally:
        os.close(read_fd)


def test_stdin_without_a_descriptor_falls_back_to_the_real_builtin(monkeypatch):
    """In-process harnesses that replace sys.stdin with a StringIO must not wedge on select."""
    monkeypatch.setattr(sys, "stdin", io.StringIO("hello\n"))
    from hermes_cli.update_cmd_wait import BoundedInput
    assert BoundedInput(timeout=30.0)() == "hello"


def test_install_and_restore_swap_the_builtin_and_put_it_back():
    from hermes_cli.update_cmd_wait import BoundedInput, install_prompt_bound, restore_prompt_bound
    original = builtins.input
    try:
        previous = install_prompt_bound(timeout=1.0, notice_every=0.5)
        assert isinstance(builtins.input, BoundedInput)
    finally:
        restore_prompt_bound(previous)
    assert builtins.input is original
