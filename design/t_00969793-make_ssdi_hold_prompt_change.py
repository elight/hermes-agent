#!/usr/bin/env python3
"""Build a scratch-only SSDI watcher gate change; never edits live cron."""
import argparse
import copy
import hashlib
import importlib.util
import json
from pathlib import Path


JOB_ID = "361af3c42746"
DEFAULT_LIVE = Path("/mnt/sdj2/hermes/profiles/bones/cron/jobs.json")
SCRIPT_NAME = "ssdi_watch_gate.py"
STATE_ROOT = "/mnt/sdj2/hermes/profiles/bones/state"
WORKSPACE = Path(__file__).resolve().parent


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def load_watcher(path):
    spec = importlib.util.spec_from_file_location("ssdi_watch_policy", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load watcher policy")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def old_policy_block(watcher):
    baseline = watcher.KNOWN_HOLD_BASELINE
    return (
        f"KNOWN-HOLD BASELINE: exempt only {baseline['file']} with mtime "
        f"{baseline['mtime_utc']} and sha256 {baseline['sha256']}. "
        "Any different or new ssdi_hold is actionable; do not suppress pending drafts or other states.\n"
        "ACTIONABLE: a pending draft older than 36 hours, any non-baseline hold, or a missing state folder.\n"
    )


def new_policy_block(watcher):
    baseline = watcher.KNOWN_HOLD_BASELINE
    return (
        f"KNOWN-HOLD BASELINE: recognize only {baseline['file']} with mtime "
        f"{baseline['mtime_utc']} and sha256 {baseline['sha256']}. "
        "Its JSON period_end must be valid; it suppresses only a pending draft whose validated "
        "period_end is the same calendar date. Any different or new ssdi_hold is actionable, even "
        "when its period_end matches; do not suppress other states.\n"
        "ACTIONABLE: a pending draft older than 36 hours is actionable unless the exact known hold "
        "above has a valid period_end equal to the draft's period_end. A missing or invalid draft period "
        "(period_start/period_end, including reversed dates), a missing or invalid period_end on the "
        "known hold, a malformed or unreadable hold, an unreadable draft, or a missing state folder "
        "must alert. Sent or absent drafts with the exact known hold are silent.\n"
    )


def old_check_block():
    return (
        f"2. {STATE_ROOT}/ssdi_pending_draft.json: status + created timestamp, and "
        f"{STATE_ROOT}/ssdi_hold existence. WATCHDOG RULE: apply the actionable-state and "
        "exact-known-hold rules below; report only file names, dates, and states."
    )


def new_check_block():
    return (
        f"2. Read {STATE_ROOT}/ssdi_pending_draft.json and {STATE_ROOT}/ssdi_hold. "
        "For a pending draft, read and validate both period_start and period_end as ISO calendar "
        "dates with start not after end; read and validate the hold's period_end. Keep only file "
        "names, canonical dates, states, and exact-known-hold metadata. A missing or invalid period, "
        "a malformed or unreadable draft or hold, or a different hold must alert. Only the exact "
        "known hold with an equal canonical period_end suppresses an old pending draft; sent or "
        "absent drafts with that exact valid hold are silent. The pre-run ssdi_watch_gate.py applies "
        "the same validation before this agent runs; a Script Output error or wakeAgent=true must "
        "follow the alert rules below."
    )


def inside_workspace(path):
    resolved = path.resolve()
    if resolved == WORKSPACE or WORKSPACE not in resolved.parents:
        raise ValueError(f"output must be inside {WORKSPACE}")
    return resolved


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--watcher", type=Path, required=True)
    parser.add_argument("--live", type=Path, default=DEFAULT_LIVE)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--descriptor", type=Path, required=True)
    parser.add_argument("--prompt-output", type=Path)
    args = parser.parse_args()
    output = inside_workspace(args.output)
    descriptor_path = inside_workspace(args.descriptor)
    watcher = load_watcher(args.watcher)
    old_block = old_policy_block(watcher)
    new_block = new_policy_block(watcher)
    old_check = old_check_block()
    new_check = new_check_block()
    live_before = sha256(args.live)
    data = json.loads(args.live.read_text(encoding="utf-8"))
    original = copy.deepcopy(data)
    matches = [job for job in data["jobs"] if job.get("id") == JOB_ID]
    if len(matches) != 1:
        raise RuntimeError("expected exactly one target job")
    job = matches[0]
    if job.get("no_agent") is not False:
        raise RuntimeError("target must remain agent-backed with no_agent=false")
    if job.get("script") is not None:
        raise RuntimeError("target already has a script; refusing to replace it")
    prompt = job["prompt"]
    if new_check in prompt or new_block in prompt:
        raise RuntimeError("new hold policy is already present")
    if prompt.count(old_check) != 1:
        raise RuntimeError("expected exactly one old CHECK step 2")
    if prompt.count(old_block) != 1:
        raise RuntimeError("expected exactly one old hold policy block")
    job["prompt"] = prompt.replace(old_check, new_check, 1).replace(old_block, new_block, 1)
    job["script"] = SCRIPT_NAME

    original_target = next(item for item in original["jobs"] if item.get("id") == JOB_ID)
    changed_fields = sorted(
        key for key in set(original_target) | set(job)
        if original_target.get(key) != job.get(key)
    )
    if changed_fields != ["prompt", "script"]:
        raise RuntimeError(f"unexpected target field changes: {changed_fields}")
    for before_job, after_job in zip(original["jobs"], data["jobs"]):
        if before_job.get("id") != JOB_ID and before_job != after_job:
            raise RuntimeError("another job changed")

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    live_after = sha256(args.live)
    if live_before != live_after:
        raise RuntimeError("live cron store changed during scratch generation")
    before_prompt = original_target["prompt"]
    descriptor = {
        "job_id": JOB_ID,
        "owner": str(args.live),
        "changed_fields": changed_fields,
        "gate_script_wired": True,
        "period_check_wired": True,
        "no_agent_preserved": True,
        "script": SCRIPT_NAME,
        "no_agent": job["no_agent"],
        "old_policy_sha256": hashlib.sha256(old_block.encode()).hexdigest(),
        "new_policy_sha256": hashlib.sha256(new_block.encode()).hexdigest(),
        "old_check_sha256": hashlib.sha256(old_check.encode()).hexdigest(),
        "new_check_sha256": hashlib.sha256(new_check.encode()).hexdigest(),
        "prompt_sha256_before": hashlib.sha256(before_prompt.encode()).hexdigest(),
        "prompt_sha256_after": hashlib.sha256(job["prompt"].encode()).hexdigest(),
        "delivery_preserved": all(
            before_job.get("deliver") == after_job.get("deliver")
            and before_job.get("failure_deliver") == after_job.get("failure_deliver")
            for before_job, after_job in zip(original["jobs"], data["jobs"])
        ),
        "schedule_preserved": all(
            before_job.get("schedule") == after_job.get("schedule")
            for before_job, after_job in zip(original["jobs"], data["jobs"])
        ),
        "enabled_preserved": all(
            before_job.get("enabled") == after_job.get("enabled")
            for before_job, after_job in zip(original["jobs"], data["jobs"])
        ),
        "live_sha256_before": live_before,
        "live_sha256_after": live_after,
        "live_unchanged": True,
        "scratch_sha256": sha256(output),
    }
    descriptor_path.write_text(json.dumps(descriptor, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.prompt_output is not None:
        prompt_output = inside_workspace(args.prompt_output)
        prompt_output.write_text(job["prompt"], encoding="utf-8")
    print("scratch job written; live_unchanged=True; changed_fields=prompt,script")


if __name__ == "__main__":
    main()
