"""The idle leg of deploy/soak-probe.sh must leave a trace (card t_1ac87af8).

The probe's idle branch (no SOAK.json — the soak slot holds no pin) printed
``soak: idle``, exited 0, and never touched SOAK.log. Nine consecutive daily
cron runs of an unpinned slot left no signal in any log while the cron booked
``last_status=ok``. Required behaviour: idle stays exit 0 and stays a
non-failure, but its line joins SOAK.log with the same UTC stamp as
PASS/FAIL, carries a consecutive idle-days count derived from the last
non-idle line in the log, stdout stays exactly one line, and SOAK.json is
still never written (a deploy owns that file).
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PROBE = REPO / "deploy" / "soak-probe.sh"

STAMPED_IDLE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z soak: idle\b")


def _run_probe(slot_dir: Path) -> subprocess.CompletedProcess[str]:
    """One probe run against a throwaway slot dir; never the live soak slot.

    The idle path touches nothing but SOAK.log, so a scrubbed PATH is enough
    and guarantees no systemctl/curl call can reach the real test VM.
    """
    env = {
        "PATH": "/usr/bin:/bin",
        "SLOT_DIR": str(slot_dir),
        "SOAK_FILE": str(slot_dir / "SOAK.json"),
        "SOAK_LOG": str(slot_dir / "SOAK.log"),
    }
    return subprocess.run(
        ["bash", str(PROBE)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def _idle_line(probe: subprocess.CompletedProcess[str]) -> str:
    """Idle stays exit 0 and prints exactly one line starting ``soak: idle``."""
    assert probe.returncode == 0, probe.stdout + probe.stderr
    lines = probe.stdout.splitlines()
    assert len(lines) == 1, probe.stdout
    assert lines[0].startswith("soak: idle"), lines[0]
    return lines[0]


def test_idle_run_is_logged_with_a_utc_stamp(tmp_path: Path) -> None:
    probe = _run_probe(tmp_path)
    line = _idle_line(probe)

    # The defect: idle printed and returned without ever appending. The log
    # must now carry the same verdict line, UTC-stamped like PASS/FAIL.
    log = (tmp_path / "SOAK.log").read_text(encoding="utf-8").splitlines()
    assert len(log) == 1, log
    assert STAMPED_IDLE.match(log[0]), log[0]
    assert log[0].endswith(line), log[0]

    # A deploy owns SOAK.json; the idle path must not create it.
    assert not (tmp_path / "SOAK.json").exists()


def test_second_idle_run_counts_the_idle_day_before_it(tmp_path: Path) -> None:
    _idle_line(_run_probe(tmp_path))
    second = _idle_line(_run_probe(tmp_path))

    # One preceding idle line in SOAK.log => the slot has been unpinned for
    # one probe interval already.
    assert "idle_days=1" in second, second

    log = (tmp_path / "SOAK.log").read_text(encoding="utf-8").splitlines()
    assert len(log) == 2, log


def test_idle_count_derives_from_the_last_non_idle_line(tmp_path: Path) -> None:
    _idle_line(_run_probe(tmp_path))
    log = tmp_path / "SOAK.log"
    log.write_text(
        log.read_text(encoding="utf-8")
        + "2026-12-14T11:00:00Z soak: PASS ref=elight-stable-2026.12.1 kind=soak\n",
        encoding="utf-8",
    )

    # The trailing idle run after that PASS line is empty: today restarts the
    # count at zero even though the log holds an older idle line.
    after_pass = _idle_line(_run_probe(tmp_path))
    assert "idle_days=0" in after_pass, after_pass
