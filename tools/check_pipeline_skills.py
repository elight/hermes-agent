#!/usr/bin/env python3
"""Gate the reviewer fan-out on installed skills (kanban card t_c9ddff52).

Each pipeline profile (the agent seats that run the review fan-out) must carry
exactly the skills Evan approved in section 10 of the role-skill mapping. This
script reads that approved list from ``pipeline_skills_approved.json`` (the
mapping encoded as data, so there is one source of truth), walks each profile's
installed skills under ``~/.hermes/profiles/<profile>/skills/``, and exits
non-zero on any difference.

Run it before turning the fan-out on, and again after every ``hermes update``:
a bundled re-sync can re-add a skill that was deliberately removed, and an
agent run can write a new skill into its own seat without approval.

Modes per profile:
  exact  - the live set must equal the expected set (reviewer seats: one
           unexpected skill inflates every prompt the seat sends).
  subset - every expected skill must be present and no removed skill may be
           present, but other skills are the seat's own business.

Exit codes: 0 approved state, 1 drift, 2 bad input (missing data/profile).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_NAME_RE = re.compile(r"^name:\s*(\S+)\s*$", re.MULTILINE)


def load_data(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if data.get("version") != 1:
        raise ValueError(f"unsupported data version: {data.get('version')!r}")
    return data


def resolve_removed(profile: dict, groups: dict) -> set[str]:
    removed: set[str] = set()
    for group in profile.get("removed_groups", []):
        if group not in groups:
            raise ValueError(f"unknown removed-group: {group}")
        removed.update(groups[group])
    removed.update(profile.get("removed_extra", []))
    return removed


def live_skills(skills_root: Path) -> set[str]:
    """Skill identity = path of each SKILL.md relative to the skills root."""
    if not skills_root.is_dir():
        raise FileNotFoundError(str(skills_root))
    return {
        str(md.relative_to(skills_root).parent.as_posix())
        for md in skills_root.rglob("SKILL.md")
    }


def frontmatter_name(skill_md: Path) -> str | None:
    parts = skill_md.read_text(encoding="utf-8-sig", errors="replace").split("---", 2)
    if len(parts) < 3:
        return None
    match = _NAME_RE.search(parts[1])
    return match.group(1) if match else None


def check_profile(name: str, profile: dict, groups: dict, profiles_root: Path) -> list[str]:
    problems: list[str] = []
    skills_root = profiles_root / name / "skills"
    try:
        live = live_skills(skills_root)
    except FileNotFoundError:
        return [f"skills root missing: {skills_root}"]

    expected = set(profile["expected"])
    removed = resolve_removed(profile, groups)
    overlap = expected & removed
    if overlap:
        problems.append(f"data error: expected ∩ removed = {sorted(overlap)}")

    for skill in sorted(expected - live):
        problems.append(f"missing expected skill: {skill}")
    if profile["mode"] == "exact":
        for skill in sorted(live - expected):
            tag = "removed skill reappeared" if skill in removed else "unexpected skill"
            problems.append(f"{tag}: {skill}")
    else:
        for skill in sorted(live & removed):
            problems.append(f"removed skill reappeared: {skill}")

    for skill in sorted(expected & live):
        md = skills_root / skill / "SKILL.md"
        fm = frontmatter_name(md)
        if fm != Path(skill).name:
            problems.append(f"frontmatter name mismatch: {skill} (name: {fm!r})")

    for skill, rels in profile.get("required_files", {}).items():
        for rel in rels:
            if not (skills_root / skill / rel).is_file():
                problems.append(f"required file missing: {skill}/{rel}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare live pipeline-profile skill installs to the approved list.")
    parser.add_argument(
        "--profiles-root",
        type=Path,
        default=Path.home() / ".hermes" / "profiles",  # health: allow HX001 -- profiles root, deliberately under the user's home, not any profile's home
        help="root holding <profile>/skills directories (default: ~/.hermes/profiles)",
    )
    parser.add_argument(
        "--data",
        type=Path,
        default=Path(__file__).with_name("pipeline_skills_approved.json"),
        help="approved-skills data file (default: the copy shipped beside this script)",
    )
    args = parser.parse_args(argv)

    try:
        data = load_data(args.data)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"DATA ERROR: {exc}", file=sys.stderr)
        return 2

    failures = 0
    for name in sorted(data["profiles"]):
        try:
            problems = check_profile(name, data["profiles"][name], data["groups"],
                                     args.profiles_root)
        except ValueError as exc:
            print(f"DATA ERROR: {name}: {exc}", file=sys.stderr)
            return 2
        if problems:
            failures += 1
            print(f"FAIL {name}:")
            for problem in problems:
                print(f"  - {problem}")
        else:
            count = len(live_skills(args.profiles_root / name / "skills"))
            print(f"PASS {name}: {count} skills installed, matches approved list "
                  f"({data['profiles'][name]['mode']} mode)")

    if failures:
        print(f"\n{failures} profile(s) drift from the approved list — "
              f"do NOT turn the reviewer fan-out on.")
        return 1
    print("\nAll pipeline profiles match the approved skill list.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
