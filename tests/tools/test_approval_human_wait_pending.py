"""``human_wait_pending`` — the public accessor behind the kanban heartbeat's
approval_pending flag (t_13f5c0a6, design t_b93ef155 D3: stamp, do not starve).

The kanban heartbeat bridge reads this to mark a still-ticking heartbeat as
parked on a human approval. It is a lock-protected read of the same-process
wait state; it must report True exactly while a window is open and False once
the wait resolves (resume clears the flag on the next beat).
"""
from __future__ import annotations

from tools.approval_human_wait import human_wait_pending, human_wait_window


def test_no_entry_reads_false():
    assert human_wait_pending("t_no_such_session") is False


def test_true_while_window_open_false_after_resume():
    with human_wait_window("s_flag"):
        assert human_wait_pending("s_flag") is True
    # Resume (window exit) clears the flag: the next heartbeat is flag-free.
    assert human_wait_pending("s_flag") is False


def test_overlapping_windows_clear_only_at_zero():
    with human_wait_window("s_two"):
        with human_wait_window("s_two"):
            assert human_wait_pending("s_two") is True
        # Inner window closed but the outer wait is still parked.
        assert human_wait_pending("s_two") is True
    assert human_wait_pending("s_two") is False


def test_flag_is_per_session():
    with human_wait_window("sA"):
        assert human_wait_pending("sB") is False
        assert human_wait_pending("sA") is True


def test_interrupted_exit_still_clears():
    """The window's finally-clause runs on any exit path, so a raised interrupt
    cannot strand the flag and advertise a park that no longer exists."""
    try:
        with human_wait_window("s_raise"):
            assert human_wait_pending("s_raise") is True
            raise RuntimeError("simulated /stop interrupt")
    except RuntimeError:
        pass
    assert human_wait_pending("s_raise") is False
