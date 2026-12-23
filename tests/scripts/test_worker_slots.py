"""Behaviour contracts for the machine-wide worker-slot helper."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


def _load_worker_slots():
    path = Path(__file__).parents[2] / "scripts" / "worker_slots.py"
    spec = importlib.util.spec_from_file_location("worker_slots_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.platforms("posix")
def test_describe_holders_ignores_stale_owner_and_counts_locked_slot(tmp_path):
    slots = _load_worker_slots()
    slot = tmp_path / "slot-0"
    slot.write_text("pid 41 (finished run)\n", encoding="utf-8")

    # An unlocked file is stale even though its owner text survives.
    assert slots.describe_holders(tmp_path, 1) == ""

    with slot.open("r+", encoding="utf-8") as holder:
        slots.fcntl.flock(holder.fileno(), slots.fcntl.LOCK_EX | slots.fcntl.LOCK_NB)
        assert slots.describe_holders(tmp_path, 1) == "  1 held by pid 41 (finished run)\n"
