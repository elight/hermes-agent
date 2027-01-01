"""Scratch tests for the SSDI pre-run wake-gate design.

Set GATE_SCRIPT to the gate module under test. All fixtures are synthetic and
live below the profile scratch directory; no live SSDI state is read or written.
"""
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from typing import Any


GATE_SCRIPT = Path(
    os.environ.get("GATE_SCRIPT")
    or str(Path(__file__).resolve().parent / "t_00969793-ssdi_watch_gate.py")
)
_spec = importlib.util.spec_from_file_location("ssdi_watch_gate_under_test", GATE_SCRIPT)
if _spec is None or _spec.loader is None:
    raise RuntimeError(f"cannot load {GATE_SCRIPT}")
gate: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)
TEMP_PARENT = Path(os.environ.get(
    "TMPDIR", "/mnt/sdj2/hermes/profiles/code-monkey/cache/scratch"
))
NOW = "2026-12-30T12:00:00+00:00"


class SSDIWatchGateDesignTests(unittest.TestCase):
    def setUp(self):
        TEMP_PARENT.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=TEMP_PARENT)
        self.root = Path(self.temporary.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.pending_path = self.state / "ssdi_pending_draft.json"
        self.hold_path = self.state / "ssdi_hold"
        self.original_baseline = dict(gate.KNOWN_HOLD_BASELINE)
        self.known_hold_bytes = b'{"period_end":"2026-12-12"}\n'

    def tearDown(self):
        gate.KNOWN_HOLD_BASELINE = self.original_baseline
        self.temporary.cleanup()

    def write_pending(self, status="pending", period_end="2026-12-12",
                      include_period=True, raw=None):
        if raw is not None:
            self.pending_path.write_bytes(raw)
            return
        data = {
            "status": status,
            "created": "2026-12-01T00:00:00+00:00",
            "to": "synthetic-to@example.invalid",
            "subject": "SYNTHETIC SUBJECT",
            "body": "SYNTHETIC BODY",
            "visit_count": 999,
            "unmatched": [{"title": "SYNTHETIC MEDICAL"}],
        }
        if include_period:
            data["period_start"] = "2026-12-01"
            data["period_end"] = period_end
        self.pending_path.write_text(json.dumps(data), encoding="utf-8")

    def make_known_hold(self, raw=None):
        raw = self.known_hold_bytes if raw is None else raw
        self.hold_path.write_bytes(raw)
        gate.KNOWN_HOLD_BASELINE = {
            "file": "ssdi_hold",
            "mtime_utc": gate.mtime_value(self.hold_path),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    def make_different_hold(self):
        old_stat = self.hold_path.stat()
        self.hold_path.write_bytes(b'{"period_end":"2026-12-12","different":true}\n')
        os.utime(self.hold_path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))

    def evaluate(self):
        if not hasattr(gate, "gate_decision"):
            return {"wakeAgent": True, "error": "gate_api_missing"}
        return gate.gate_decision(self.state, gate.parse_instant(NOW))

    def assert_wakes(self, result, error=None, reason=None):
        self.assertIs(result["wakeAgent"], True, result)
        if error is not None:
            self.assertEqual(result.get("error"), error, result)
        if reason is not None:
            self.assertEqual(result.get("reason"), reason, result)

    def test_known_hold_matching_pending_period_skips_agent(self):
        self.write_pending(period_end="2026-12-12")
        self.make_known_hold()
        result = self.evaluate()
        self.assertIs(result["wakeAgent"], False, result)
        encoded = json.dumps(result, sort_keys=True)
        for marker in ("synthetic-to@example.invalid", "SYNTHETIC SUBJECT",
                       "SYNTHETIC BODY", "SYNTHETIC MEDICAL"):
            self.assertNotIn(marker, encoded)

    def test_known_hold_different_pending_period_wakes_agent(self):
        self.write_pending(period_end="2026-12-11")
        self.make_known_hold()
        self.assert_wakes(self.evaluate(), reason="pending")

    def test_missing_pending_period_end_wakes_with_error(self):
        self.write_pending(include_period=False)
        self.make_known_hold()
        self.assert_wakes(self.evaluate(), error="pending_period_invalid")

    def test_different_hold_wakes_agent_even_with_matching_period(self):
        self.write_pending(period_end="2026-12-12")
        self.make_known_hold()
        self.make_different_hold()
        self.assert_wakes(self.evaluate(), reason="hold")

    def test_sent_and_absent_draft_with_known_hold_skip_agent(self):
        for status in ("sent", "absent"):
            with self.subTest(status=status):
                self.pending_path.unlink(missing_ok=True)
                if status == "sent":
                    self.write_pending(status="sent", include_period=False)
                self.make_known_hold()
                self.assertIs(self.evaluate()["wakeAgent"], False)

    def test_no_hold_old_pending_wakes_as_pending(self):
        self.write_pending(period_end="2026-12-12")
        self.assert_wakes(self.evaluate(), reason="pending")

    def test_malformed_hold_and_unreadable_draft_wake_with_errors(self):
        self.write_pending(status="sent", include_period=False)
        self.make_known_hold(raw=b'{not json}\n')
        self.assert_wakes(self.evaluate(), error="hold_invalid")
        self.write_pending(raw=b'{not json}\n')
        self.assert_wakes(self.evaluate(), error="pending_unreadable")
        self.write_pending(status="sent", include_period=False)
        self.hold_path.write_text('{"reason":"synthetic"}\n', encoding="utf-8")
        self.assert_wakes(self.evaluate(), error="hold_invalid")
        self.pending_path.unlink()
        self.pending_path.mkdir()
        self.assert_wakes(self.evaluate(), error="pending_unreadable")


if __name__ == "__main__":
    unittest.main()
