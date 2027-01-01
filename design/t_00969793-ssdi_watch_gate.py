#!/usr/bin/env python3
"""Read-only pre-run gate for the bones SSDI watcher.

The gate runs before the existing agent-backed cron job. It returns the cron
wake-gate JSON as its last stdout line. Only the exact reviewed hold can suppress that
agent run: for an old pending draft its validated period must match, and for a sent or
absent draft the exact valid hold is sufficient. Every other state wakes the agent so the
existing reminder and delivery policy still applies.

No draft, hold, sent-log, reminder, or mail contents are emitted. The default
state directory is the absolute state directory beside this script's profile
``scripts`` directory; cron resolves the script inside the owning profile.
"""
import datetime as dt
import hashlib
import json
from pathlib import Path
import stat
import sys


PROFILE_HOME = Path(__file__).resolve().parent.parent
DEFAULT_STATE_DIR = PROFILE_HOME / "state"
KNOWN_HOLD_BASELINE = {
    "file": "ssdi_hold",
    "mtime_utc": "2026-12-12T21:49:00.724624+00:00",
    "sha256": "28fdd8d50b69c64c27760903d68e169fe4931b74a2b3faca3158b00e40cfe7b3",
}
OLD_PENDING_SECONDS = 36 * 60 * 60


class StateError(RuntimeError):
    """A safe, fixed error code for an unreadable or invalid state shape."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def parse_instant(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def mtime_value(path):
    return dt.datetime.fromtimestamp(path.stat().st_mtime, dt.UTC).isoformat()


def canonical_period(value):
    if not isinstance(value, str):
        return None
    try:
        return dt.date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        return None


def _regular_file(path, error_code):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise StateError(error_code) from error
    if not stat.S_ISREG(info.st_mode):
        raise StateError(error_code)
    return True


def _json_object(raw, error_code):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError) as error:
        raise StateError(error_code) from error
    if not isinstance(value, dict):
        raise StateError(error_code)
    return value


def read_pending(path):
    if not _regular_file(path, "pending_unreadable"):
        return {"present": False, "status": "missing", "period_end": None}
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise StateError("pending_unreadable") from error
    data = _json_object(raw, "pending_unreadable")
    status = data.get("status")
    if status not in {"pending", "sent"}:
        raise StateError("pending_unreadable")
    result = {
        "present": True,
        "status": status,
        "created": data.get("created"),
        "mtime_utc": None,
        "period_end": None,
    }
    try:
        result["mtime_utc"] = mtime_value(path)
    except OSError as error:
        raise StateError("pending_unreadable") from error
    if status == "pending":
        start = canonical_period(data.get("period_start"))
        end = canonical_period(data.get("period_end"))
        if start is None or end is None:
            raise StateError("pending_period_invalid")
        if dt.date.fromisoformat(start) > dt.date.fromisoformat(end):
            raise StateError("pending_period_invalid")
        result["period_end"] = end
    return result


def read_hold(path):
    if not _regular_file(path, "hold_unreadable"):
        return None
    try:
        raw = path.read_bytes()
        modified = mtime_value(path)
    except OSError as error:
        raise StateError("hold_unreadable") from error
    data = _json_object(raw, "hold_invalid")
    period_end = canonical_period(data.get("period_end"))
    if period_end is None:
        raise StateError("hold_invalid")
    return {
        "present": True,
        "file": path.name,
        "period_end": period_end,
        "mtime_utc": modified,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def read_sent_log(path):
    if not _regular_file(path, "sent_log_unreadable"):
        return
    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except (OSError, UnicodeError) as error:
        raise StateError("sent_log_unreadable") from error
    if lines:
        _json_object(lines[-1], "sent_log_unreadable")


def read_reminder(path):
    if not _regular_file(path, "reminder_unreadable"):
        return
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise StateError("reminder_unreadable") from error
    _json_object(raw, "reminder_unreadable")


def _known_hold(hold, baseline):
    if hold is None:
        return False
    try:
        same_time = parse_instant(hold["mtime_utc"]) == parse_instant(baseline["mtime_utc"])
        return bool(
            hold["file"] == baseline["file"]
            and hold["sha256"] == baseline["sha256"]
            and same_time
        )
    except (KeyError, TypeError):
        return False


def _wake(reason, pending=None, hold=None, error=None, known=False):
    result = {"wakeAgent": True, "reason": reason}
    if error is not None:
        result["error"] = error
    if pending is not None:
        result["pending"] = {
            "status": pending["status"],
            "period_end": pending.get("period_end"),
        }
    if hold is not None:
        result["hold"] = {
            "present": True,
            "known": known,
            "period_end": hold.get("period_end"),
        }
    return result


def _gate_decision(state_dir, now, baseline):
    if not state_dir.is_dir():
        raise StateError("state_missing")
    pending = read_pending(state_dir / "ssdi_pending_draft.json")
    hold = read_hold(state_dir / "ssdi_hold")
    # These checks prevent the gate from hiding an existing auxiliary-state
    # error when it suppresses the agent for the known hold.
    read_sent_log(state_dir / "ssdi_sent_log.jsonl")
    read_reminder(state_dir / "ssdi_watch_reminder.json")

    known = _known_hold(hold, baseline)
    if hold is not None and not known:
        return _wake("hold", pending, hold, known=False)
    if known and pending["status"] in {"missing", "sent"}:
        return {"wakeAgent": False}
    if pending["status"] != "pending":
        return _wake("none", pending, hold, known=known)

    created = parse_instant(pending.get("created")) or parse_instant(pending.get("mtime_utc"))
    if created is None:
        return _wake("pending_unknown_age", pending, hold, known=known)
    if (now - created).total_seconds() <= OLD_PENDING_SECONDS:
        return _wake("none", pending, hold, known=known)
    if known and hold is not None and pending["period_end"] == hold["period_end"]:
        return {"wakeAgent": False}
    return _wake("pending", pending, hold, known=known)


def gate_decision(state_dir, now, baseline=None):
    """Return only safe wake-gate metadata; never fail open to silence."""
    baseline = KNOWN_HOLD_BASELINE if baseline is None else baseline
    try:
        if now is None:
            raise StateError("invalid_now")
        return _gate_decision(Path(state_dir), now, baseline)
    except StateError as error:
        return {"wakeAgent": True, "error": error.code}
    except Exception:
        return {"wakeAgent": True, "error": "gate_error"}


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--now")
    args = parser.parse_args(argv)
    now = parse_instant(args.now) if args.now else dt.datetime.now(dt.UTC)
    result = gate_decision(args.state_dir, now)
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
