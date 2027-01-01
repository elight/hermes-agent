"""Scratch-only acceptance tests for the SSDI watcher hold design.

Set WATCH_SCRIPT to the old or proposed ssdi_watch_check.py.  The tests use
synthetic state and override only the hold identity baseline; they never read
or write live SSDI state, mail, cron, or a real letter.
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


SCRIPT = Path(os.environ.get("WATCH_SCRIPT", ""))
if not SCRIPT:
    raise RuntimeError("set WATCH_SCRIPT to the watcher script under test")
_spec = importlib.util.spec_from_file_location("ssdi_watch_check_under_test", SCRIPT)
if _spec is None or _spec.loader is None:
    raise RuntimeError(f"cannot load {SCRIPT}")
watch: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)
PRODUCTION_BASELINE = dict(watch.KNOWN_HOLD_BASELINE)
TEMP_PARENT = Path(os.environ.get("TMPDIR", "/mnt/sdj2/hermes/profiles/code-monkey/cache/scratch"))
NOW = "2026-12-30T12:00:00+00:00"


class SSDIWatchHoldDesignTests(unittest.TestCase):
    def setUp(self):
        TEMP_PARENT.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=TEMP_PARENT)
        self.root = Path(self.temporary.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.pending_path = self.state / "ssdi_pending_draft.json"
        self.hold_path = self.state / "ssdi_hold"
        self.original_baseline = dict(watch.KNOWN_HOLD_BASELINE)
        self.known_hold_bytes = b'{"period_end":"2026-12-12","reason":"synthetic"}\n'

    def tearDown(self):
        watch.KNOWN_HOLD_BASELINE = self.original_baseline
        self.temporary.cleanup()

    def write_pending(self, status="pending", period_end="2026-12-12", include_period=True,
                      created="2026-12-01T00:00:00+00:00", raw=None):
        if raw is not None:
            if isinstance(raw, bytes):
                self.pending_path.write_bytes(raw)
            else:
                self.pending_path.write_text(raw, encoding="utf-8")
            return
        data = {
            "status": status,
            "created": created,
            "to": "synthetic-to@example.invalid",
            "subject": "SYNTHETIC SUBJECT",
            "body": "SYNTHETIC BODY",
            "visit_count": 999,
            "unmatched": [{"title": "SYNTHETIC MEDICAL"}],
            "raw_tsv": "SYNTHETIC RAW",
        }
        if include_period:
            data["period_start"] = "2026-12-01"
            data["period_end"] = period_end
        self.pending_path.write_text(json.dumps(data), encoding="utf-8")

    def make_known_hold(self, raw=None):
        raw = self.known_hold_bytes if raw is None else raw
        self.hold_path.write_bytes(raw)
        watch.KNOWN_HOLD_BASELINE = {
            "file": "ssdi_hold",
            "mtime_utc": watch.mtime_value(self.hold_path),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }

    def make_different_hold(self, raw=b'{"period_end":"2026-12-12","reason":"different"}\n'):
        # Keep the old timestamp so the test also proves that mtime alone is not
        # enough to recognize the reviewed hold.
        old_stat = self.hold_path.stat()
        self.hold_path.write_bytes(raw)
        os.utime(self.hold_path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))

    def evaluate(self, previous=None, now=None):
        try:
            report = watch.inspect_state(self.state)
        except (OSError, RuntimeError, ValueError, TypeError) as error:
            return watch.error_envelope(self.state, error)
        return watch.policy_decision(
            report, self.state, watch.parse_instant(now or NOW), previous or {}
        )

    def assert_silent(self, result):
        self.assertEqual(result["decision"], "silent", result)
        self.assertFalse(result["deliver"], result)
        self.assertEqual(result["actionable"], [], result)

    def assert_alerts(self, result):
        self.assertIn(result["decision"], {"reminder", "error"}, result)
        self.assertTrue(result["deliver"], result)
        if result["decision"] == "reminder":
            self.assertTrue(result["actionable"], result)

    def test_reviewed_known_hold_identity_is_unchanged(self):
        self.assertEqual(PRODUCTION_BASELINE["file"], "ssdi_hold")
        self.assertEqual(
            PRODUCTION_BASELINE["mtime_utc"], "2026-12-12T21:49:00.724624+00:00"
        )
        self.assertEqual(
            PRODUCTION_BASELINE["sha256"],
            "28fdd8d50b69c64c27760903d68e169fe4931b74a2b3faca3158b00e40cfe7b3",
        )

    def test_known_hold_matching_pending_period_is_silent(self):
        self.write_pending(period_end="2026-12-12")
        self.make_known_hold()
        self.assert_silent(self.evaluate())

    def test_known_hold_different_pending_period_still_reminds(self):
        self.write_pending(period_end="2026-12-11")
        self.make_known_hold()
        result = self.evaluate()
        self.assert_alerts(result)
        self.assertEqual(result["decision"], "reminder")
        self.assertEqual([item["state"] for item in result["actionable"]], ["pending"])

    def test_missing_pending_period_end_fails_closed(self):
        self.write_pending(include_period=False)
        self.make_known_hold()
        result = self.evaluate()
        self.assertEqual(result["decision"], "error", result)
        self.assertTrue(result["deliver"], result)
        self.assertIn("pending_period_invalid", result["response"])

    def test_missing_hold_period_end_fails_closed_even_for_sent_draft(self):
        self.write_pending(status="sent", include_period=False)
        self.make_known_hold(raw=b'{"reason":"synthetic"}\n')
        self.assert_alerts(self.evaluate())

    def test_different_hold_does_not_suppress_matching_period(self):
        self.write_pending(period_end="2026-12-12")
        self.make_known_hold()
        self.make_different_hold()
        result = self.evaluate()
        self.assert_alerts(result)
        self.assertEqual(result["decision"], "reminder")
        self.assertIn("hold", [item["state"] for item in result["actionable"]])

    def test_sent_and_absent_draft_with_known_hold_are_silent(self):
        for status in ("sent", "absent"):
            with self.subTest(status=status):
                self.pending_path.unlink(missing_ok=True)
                if status == "sent":
                    self.write_pending(status="sent", include_period=False)
                self.make_known_hold()
                self.assert_silent(self.evaluate())

    def test_malformed_known_hold_fails_closed_even_for_sent_draft(self):
        self.write_pending(status="sent", include_period=False)
        self.make_known_hold(raw=b'{not json}\n')
        self.assert_alerts(self.evaluate())

    def test_unreadable_draft_fails_closed(self):
        self.write_pending(raw=b'{not json}\n')
        self.make_known_hold()
        result = self.evaluate()
        self.assertEqual(result["decision"], "error", result)
        self.assertTrue(result["deliver"], result)

    def test_daily_reminder_rules_are_unchanged(self):
        self.write_pending(period_end="2026-12-11")
        first = self.evaluate()
        self.assertEqual(first["decision"], "reminder")
        second = self.evaluate(first["next_previous"])
        self.assertEqual(second["decision"], "cooldown")
        self.assertEqual(second["response"], "NO_REPLY")
        self.assertFalse(second["deliver"])
        # A later calendar day in the watcher timezone is due again.
        third = self.evaluate(
            second["next_previous"], now="2026-12-31T12:00:00+00:00"
        )
        self.assertEqual(third["decision"], "reminder")
        self.assertTrue(third["deliver"])

    def test_reports_and_warnings_exclude_content_fields(self):
        self.write_pending(period_end="2026-12-11")
        self.make_known_hold()
        result = self.evaluate()
        self.assertEqual(result["decision"], "reminder")
        report = watch.inspect_state(self.state)
        for payload in (report, result):
            encoded = json.dumps(payload, sort_keys=True)
            for marker in (
                "synthetic-to@example.invalid", "SYNTHETIC SUBJECT", "SYNTHETIC BODY",
                "SYNTHETIC MEDICAL", "SYNTHETIC RAW", "different",
            ):
                self.assertNotIn(marker, encoded)
        for warning in result["actionable"]:
            self.assertEqual(set(warning), {"file", "date", "state"})
        self.assertNotIn("reason", report["hold"])
        self.assertNotIn("to", report["pending"])
        self.assertNotIn("subject", report["pending"])
        self.assertNotIn("body", report["pending"])


if __name__ == "__main__":
    unittest.main()
