"""Scheduler-path acceptance tests for the SSDI watcher gate design.

The gate decision is real; only the subprocess runner is replaced so the test
can use synthetic state without reading live SSDI files. The scheduler's real
_prepare_job_prompt and _build_job_prompt paths make the wake/silent decision.
"""
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parent
GATE_PATH = ROOT / "t_00969793-ssdi_watch_gate.py"
GENERATOR_PATH = ROOT / "t_00969793-make_ssdi_hold_prompt_change.py"
NOW = dt.datetime(2026, 12, 30, 12, tzinfo=dt.UTC)


def load_gate():
    spec = importlib.util.spec_from_file_location("ssdi_gate_scheduler_test", GATE_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {GATE_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_generator():
    spec = importlib.util.spec_from_file_location("ssdi_generator_scheduler_test", GENERATOR_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {GENERATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def seed_state(root, gate, status="pending", period_end="2026-12-12", include_period=True):
    state = root / "state"
    state.mkdir()
    pending = state / "ssdi_pending_draft.json"
    if status != "absent":
        data = {
            "status": status,
            "created": "2026-12-01T00:00:00+00:00",
            "to": "synthetic-to@example.invalid",
            "subject": "SYNTHETIC SUBJECT",
        }
        if include_period:
            data["period_start"] = "2026-12-01"
            data["period_end"] = period_end
        pending.write_text(json.dumps(data), encoding="utf-8")
    hold = state / "ssdi_hold"
    raw = b'{"period_end":"2026-12-12"}\n'
    hold.write_bytes(raw)
    gate.KNOWN_HOLD_BASELINE.clear()
    gate.KNOWN_HOLD_BASELINE.update({
        "file": "ssdi_hold",
        "mtime_utc": gate.mtime_value(hold),
        "sha256": hashlib.sha256(raw).hexdigest(),
    })
    return state


def prepare_with_gate(monkeypatch, state, gate):
    from cron import scheduler

    output = json.dumps(gate.gate_decision(state, NOW), sort_keys=True)
    generator = load_generator()
    monkeypatch.setattr(
        scheduler,
        "_run_job_script_with_claim_heartbeat",
        lambda *args, **kwargs: (True, output),
    )
    job = {
        "id": "361af3c42746",
        "name": "synthetic SSDI watch",
        "prompt": generator.new_check_block() + "\n" + generator.new_policy_block(gate),
        "script": "ssdi_watch_gate.py",
        "no_agent": False,
        "skills": [],
    }
    early, prompt = scheduler._prepare_job_prompt(
        job, job["id"], job["name"], None, None
    )
    return early, prompt, output


def assert_silent(early, prompt):
    assert early is not None
    assert early[0] is True
    assert early[2] == "[SILENT]"
    assert prompt is None


def test_matching_known_hold_takes_real_scheduler_silent_branch(tmp_path, monkeypatch):
    gate = load_gate()
    state = seed_state(tmp_path, gate)
    early, prompt, _output = prepare_with_gate(monkeypatch, state, gate)
    assert_silent(early, prompt)


def test_different_period_and_missing_period_do_not_take_silent_branch(tmp_path, monkeypatch):
    gate = load_gate()
    state = seed_state(tmp_path, gate, period_end="2026-12-11")
    early, prompt, output = prepare_with_gate(monkeypatch, state, gate)
    assert early is None
    assert prompt is not None
    assert "Script Output" in prompt
    assert "wakeAgent" in output

    gate.KNOWN_HOLD_BASELINE.clear()
    gate.KNOWN_HOLD_BASELINE.update({
        "file": "ssdi_hold",
        "mtime_utc": gate.mtime_value(state / "ssdi_hold"),
        "sha256": hashlib.sha256((state / "ssdi_hold").read_bytes()).hexdigest(),
    })
    (state / "ssdi_pending_draft.json").write_text(
        json.dumps({"status": "pending", "created": "2026-12-01T00:00:00+00:00"}),
        encoding="utf-8",
    )
    early, prompt, output = prepare_with_gate(monkeypatch, state, gate)
    assert early is None
    assert prompt is not None
    assert "pending_period_invalid" in prompt
    assert "pending_period_invalid" in output
    assert "must alert" in prompt


def test_different_hold_does_not_take_real_scheduler_silent_branch(tmp_path, monkeypatch):
    gate = load_gate()
    state = seed_state(tmp_path, gate)
    hold = state / "ssdi_hold"
    old_stat = hold.stat()
    hold.write_bytes(b'{"period_end":"2026-12-12","different":true}\n')
    os.utime(hold, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    early, prompt, output = prepare_with_gate(monkeypatch, state, gate)
    assert early is None
    assert prompt is not None
    assert json.loads(output)["reason"] == "hold"
    assert "must alert" in prompt


def test_sent_and_absent_known_hold_take_real_scheduler_silent_branch(tmp_path, monkeypatch):
    gate = load_gate()
    for status in ("sent", "absent"):
        root = tmp_path / status
        root.mkdir()
        state = seed_state(root, gate, status=status, include_period=False)
        early, prompt, _output = prepare_with_gate(monkeypatch, state, gate)
        assert_silent(early, prompt)
