"""Gates for scripts/check_spec_test_plan.py (kanban card t_d368bbd5).

The PM spec seat writes requirements as ``R-<n>:`` lines and a numbered test
plan as ``TP-<n> (covers R-<m>):`` lines. This checker is what makes
"every requirement has a test" mechanically true, so its red/green contract
is pinned here line by line:

- green: every requirement named by at least one test item;
- red: a requirement with no item, an item naming no requirement, an item
  naming a requirement that does not exist, duplicate numbers, and a spec
  with no requirements or no plan at all (it cannot be checked);
- the CLI exit codes (0 green, 1 red) are proven by a real subprocess run.

The script is stdlib-only, so this file loads it by path (same pattern as
``_load_checker`` in tests/skills/test_pipeline_prompts.py) and needs no
repo imports.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_spec_test_plan.py"

_GOOD_SPEC = """\
# Widget settings spec

## Requirements
R-1: The user can save settings and sees a "Saved" toast.
R-2: The user can reset settings after a confirm dialog.

## Test plan
TP-1 (covers R-1): Open Settings, click "Save", see the toast "Saved".
TP-2 (covers R-2): Open Settings, click "Reset", confirm, see "Settings reset".
"""


def _load_script():
    spec = importlib.util.spec_from_file_location("check_spec_test_plan", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "spec.md"
    path.write_text(text, encoding="utf-8")
    return path


def test_green_on_a_complete_spec(tmp_path: Path) -> None:
    mod = _load_script()
    assert mod.main([str(_write(tmp_path, _GOOD_SPEC))]) == 0


def test_red_on_a_requirement_with_no_test_item(tmp_path: Path) -> None:
    mod = _load_script()
    broken = _GOOD_SPEC.replace(
        'TP-2 (covers R-2): Open Settings, click "Reset", confirm, see "Settings reset".\n',
        "",
    )
    assert mod.main([str(_write(tmp_path, broken))]) == 1


def test_red_on_a_test_item_naming_no_requirement(tmp_path: Path) -> None:
    mod = _load_script()
    broken = _GOOD_SPEC.replace(
        "TP-2 (covers R-2):",
        "TP-2:",
    )
    assert mod.main([str(_write(tmp_path, broken))]) == 1


def test_red_on_a_test_item_naming_an_unknown_requirement(tmp_path: Path) -> None:
    mod = _load_script()
    broken = _GOOD_SPEC.replace("TP-2 (covers R-2):", "TP-2 (covers R-9):")
    assert mod.main([str(_write(tmp_path, broken))]) == 1


def test_red_on_duplicate_requirement_numbers(tmp_path: Path) -> None:
    mod = _load_script()
    broken = _GOOD_SPEC.replace(
        "R-2: The user can reset settings after a confirm dialog.",
        "R-1: A second requirement reusing the number R-1.",
    )
    assert mod.main([str(_write(tmp_path, broken))]) == 1


def test_red_on_duplicate_test_item_numbers(tmp_path: Path) -> None:
    mod = _load_script()
    broken = _GOOD_SPEC.replace("TP-2 (covers R-2):", "TP-1 (covers R-2):")
    assert mod.main([str(_write(tmp_path, broken))]) == 1


def test_red_on_a_spec_with_no_requirements(tmp_path: Path) -> None:
    mod = _load_script()
    assert mod.main([str(_write(tmp_path, "# Spec\n\n## Test plan\n"))]) == 1


def test_red_on_a_spec_with_no_test_plan(tmp_path: Path) -> None:
    mod = _load_script()
    broken = _GOOD_SPEC.split("## Test plan")[0]
    assert mod.main([str(_write(tmp_path, broken))]) == 1


def test_bullet_and_bold_marker_forms_are_accepted(tmp_path: Path) -> None:
    """A PM may write `- R-1: ...` or `**R-1**: ...`; both parse."""
    mod = _load_script()
    spec = (
        "## Requirements\n"
        '- R-1: Save shows a "Saved" toast.\n'
        "**R-2**: Reset needs a confirm dialog.\n"
        "## Test plan\n"
        '- TP-1 (covers R-1): Click "Save", see the toast "Saved".\n'
        'TP-2 (covers R-2): Click "Reset", see the confirm dialog.\n'
    )
    assert mod.main([str(_write(tmp_path, spec))]) == 0


def test_reference_on_a_continuation_line_counts(tmp_path: Path) -> None:
    """The TP block owns its continuation lines until the next item/heading."""
    mod = _load_script()
    spec = (
        "## Requirements\n"
        'R-1: Save shows a "Saved" toast.\n'
        "## Test plan\n"
        "TP-1:\n"
        '    Covers R-1. Click "Save", see the toast "Saved".\n'
    )
    assert mod.main([str(_write(tmp_path, spec))]) == 0


def test_two_specs_both_passing_are_checked_file_by_file(tmp_path: Path) -> None:
    mod = _load_script()
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    a.write_text(_GOOD_SPEC, encoding="utf-8")
    b.write_text(_GOOD_SPEC.replace("TP-2 (covers R-2):", "TP-2:"), encoding="utf-8")
    assert mod.main([str(a), str(b)]) == 1


def test_cli_exit_codes_via_subprocess(tmp_path: Path) -> None:
    """The card's done-when proof, at the CLI level: red file exits 1,
    green file exits 0. check=False because the red leg asserts nonzero."""
    green = _write(tmp_path, _GOOD_SPEC)
    red_dir = tmp_path / "red"
    red_dir.mkdir()
    red = _write(
        red_dir, _GOOD_SPEC.replace("TP-2 (covers R-2):", "TP-2 (covers R-7):")
    )
    ok = subprocess.run(
        [sys.executable, str(SCRIPT), str(green)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    bad = subprocess.run(
        [sys.executable, str(SCRIPT), str(red)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert ok.returncode == 0, ok.stderr
    assert bad.returncode == 1
    assert "R-7" in bad.stderr or "TP-2" in bad.stderr
