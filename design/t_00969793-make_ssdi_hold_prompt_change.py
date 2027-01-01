#!/usr/bin/env python3
"""Build a scratch-only SSDI watcher hold-prompt change; never edits live cron."""
import argparse
import copy
import hashlib
import importlib.util
import json
from pathlib import Path


JOB_ID = "361af3c42746"
DEFAULT_LIVE = Path("/mnt/sdj2/hermes/profiles/bones/cron/jobs.json")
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
    policy = watcher.PROMPT_POLICY
    start = policy.index("KNOWN-HOLD BASELINE:")
    end = policy.index("REMINDER:", start)
    return policy[start:end]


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
    live_before = sha256(args.live)
    data = json.loads(args.live.read_text(encoding="utf-8"))
    original = copy.deepcopy(data)
    matches = [job for job in data["jobs"] if job.get("id") == JOB_ID]
    if len(matches) != 1:
        raise RuntimeError("expected exactly one target job")
    job = matches[0]
    prompt = job["prompt"]
    if prompt.count(old_block) != 1:
        raise RuntimeError("expected exactly one old hold policy block")
    if new_block in prompt:
        raise RuntimeError("new hold policy is already present")
    job["prompt"] = prompt.replace(old_block, new_block, 1)
    for before_job, after_job in zip(original["jobs"], data["jobs"]):
        if before_job.get("id") == JOB_ID:
            before_copy = before_job.copy()
            after_copy = after_job.copy()
            before_copy.pop("prompt")
            after_copy.pop("prompt")
            if before_copy != after_copy:
                raise RuntimeError("unexpected target job field change")
        elif before_job != after_job:
            raise RuntimeError("another job changed")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    live_after = sha256(args.live)
    if live_before != live_after:
        raise RuntimeError("live cron store changed during scratch generation")
    before_prompt = next(item for item in original["jobs"] if item.get("id") == JOB_ID)["prompt"]
    descriptor = {
        "job_id": JOB_ID,
        "owner": str(args.live),
        "changed_fields": ["prompt"],
        "old_policy_sha256": hashlib.sha256(old_block.encode()).hexdigest(),
        "new_policy_sha256": hashlib.sha256(new_block.encode()).hexdigest(),
        "prompt_sha256_before": hashlib.sha256(before_prompt.encode()).hexdigest(),
        "prompt_sha256_after": hashlib.sha256(job["prompt"].encode()).hexdigest(),
        "delivery_preserved": True,
        "schedule_preserved": True,
        "enabled_preserved": True,
        "live_sha256_before": live_before,
        "live_sha256_after": live_after,
        "live_unchanged": True,
        "scratch_sha256": sha256(output),
    }
    descriptor_path.write_text(json.dumps(descriptor, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.prompt_output is not None:
        prompt_output = inside_workspace(args.prompt_output)
        prompt_output.write_text(job["prompt"], encoding="utf-8")
    print("scratch job written; live_unchanged=True; changed_fields=prompt")


if __name__ == "__main__":
    main()
