"""Scratch tests for the current-prompt SSDI hold change generator."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parent
GENERATOR_PATH = ROOT / "t_00969793-make_ssdi_hold_prompt_change.py"
WATCHER_PATH = Path(os.environ.get("WATCH_SCRIPT", ""))
if not WATCHER_PATH:
    raise RuntimeError("set WATCH_SCRIPT to the proposed watcher policy")
TEMP_PARENT = Path(os.environ.get("TMPDIR", "/mnt/sdj2/hermes/profiles/code-monkey/cache/scratch"))


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


generator = load_module("ssdi_hold_prompt_generator", GENERATOR_PATH)
watcher = load_module("ssdi_hold_prompt_watcher", WATCHER_PATH)


class SSDIHoldPromptGeneratorTests(unittest.TestCase):
    def setUp(self):
        TEMP_PARENT.mkdir(parents=True, exist_ok=True)
        (ROOT / "scratch").mkdir(exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(dir=ROOT / "scratch")
        self.root = Path(self.temporary.name)
        self.old_block = generator.old_policy_block(watcher)
        self.new_block = generator.new_policy_block(watcher)
        self.prompt = "prefix\n" + self.old_block + "REMINDER: keep daily\nDELIVERY: keep route\n"
        self.target = {
            "id": generator.JOB_ID,
            "prompt": self.prompt,
            "deliver": "matrix:test-normal",
            "failure_deliver": "matrix:test-failure",
            "schedule": {"expr": "0 10 * * *"},
            "enabled": True,
            "state": "scheduled",
            "script": None,
        }
        self.other = {"id": "other", "prompt": "untouched", "enabled": False}
        self.live = self.root / "jobs.json"
        self.live.write_text(
            json.dumps({"jobs": [self.target, self.other]}), encoding="utf-8"
        )
        self.output = self.root / "generated.json"
        self.descriptor = self.root / "descriptor.json"
        self.prompt_output = self.root / "prompt.txt"

    def tearDown(self):
        self.temporary.cleanup()

    def run_generator(self, live=None):
        return subprocess.run(
            [
                sys.executable,
                str(GENERATOR_PATH),
                "--watcher",
                str(WATCHER_PATH),
                "--live",
                str(live or self.live),
                "--output",
                str(self.output),
                "--descriptor",
                str(self.descriptor),
                "--prompt-output",
                str(self.prompt_output),
            ],
            text=True,
            capture_output=True,
            check=False,
        )

    def test_only_target_prompt_changes_and_live_copy_is_unchanged(self):
        before = self.live.read_bytes()
        result = self.run_generator()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.live.read_bytes(), before)
        generated = json.loads(self.output.read_text(encoding="utf-8"))
        generated_target = next(job for job in generated["jobs"] if job["id"] == generator.JOB_ID)
        self.assertEqual(generated_target["prompt"].count(self.new_block), 1)
        self.assertNotIn(self.old_block, generated_target["prompt"])
        self.assertTrue(generated_target["prompt"].endswith("REMINDER: keep daily\nDELIVERY: keep route\n"))
        self.assertEqual(self.prompt_output.read_text(encoding="utf-8"), generated_target["prompt"])
        for key, value in self.target.items():
            if key != "prompt":
                self.assertEqual(generated_target[key], value, key)
        self.assertEqual(
            next(job for job in generated["jobs"] if job["id"] == "other"), self.other
        )
        descriptor = json.loads(self.descriptor.read_text(encoding="utf-8"))
        self.assertEqual(descriptor["changed_fields"], ["prompt"])
        self.assertTrue(descriptor["live_unchanged"])
        self.assertTrue(descriptor["delivery_preserved"])
        self.assertTrue(descriptor["schedule_preserved"])
        self.assertTrue(descriptor["enabled_preserved"])

    def test_missing_old_policy_is_refused_without_output(self):
        self.target["prompt"] = "prefix\nREMINDER: keep daily\n"
        self.live.write_text(json.dumps({"jobs": [self.target, self.other]}), encoding="utf-8")
        result = self.run_generator()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.descriptor.exists())
        self.assertFalse(self.prompt_output.exists())

    def test_new_policy_is_not_applied_twice(self):
        self.target["prompt"] = "prefix\n" + self.new_block + "REMINDER: keep daily\n"
        self.live.write_text(json.dumps({"jobs": [self.target, self.other]}), encoding="utf-8")
        result = self.run_generator()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
