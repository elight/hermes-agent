#!/usr/bin/env python3
"""Gate: a PM feature spec must carry one numbered test item per requirement.

The PM spec seat (``docs/pipeline-prompts/pm-spec.md``, cards t_1d138688 and
t_d368bbd5) writes requirements as ``R-<n>:`` lines and a test plan as
``TP-<n> (covers R-<m>):`` lines. This checker makes "every requirement has
a test" mechanically checkable before the build starts:

- every ``R-<n>`` requirement is named by the cover clause of at least one
  ``TP-<n>`` item;
- every ``TP-<n>`` item names at least one ``R-<m>`` that exists;
- requirement and item numbers are each used once;
- a spec with no requirements or no test plan fails: it cannot be checked.

Coverage is attributed ONLY from the ``(covers R-<m>…)`` clause written
between a TP item's id and its colon. Continuation lines and prose anywhere
else never add coverage: round-1 review on card t_d368bbd5 measured a spec
where a malformed adjacent line (``TP-3 (covers R-3):Click``, no space after
the colon) was folded into the previous item's block and credited to it, and
the gate went green with R-3 having no live test item. A long item may still
wrap onto indented lines; those lines are prose. A requirement or item may
be a plain line, a bullet (``- R-1: ...``) or bold (``**R-1**: ...``). Exit
code 0 = every file passes; 1 = at least one failure, printed to stderr as
``FAIL <file>:<line>: <msg>``. Stdlib only; runs on any python3.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# A definition line starts with the id (optional bullet / bold wrappers) and
# a colon: `R-1: ...`, `- TP-2 (covers R-1): ...`, `**TP-3**: ...`.
_DEF_PATTERNS = {
    "R": re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?R-(\d+)(?:\*\*)?\s*:(?=\s|$)"),
    # A TP line carries its cover clause between the id and the colon:
    # `TP-1 (covers R-1): ...`. The clause holds no second colon, and it is
    # the ONLY place coverage may be credited (see module docstring).
    "TP": re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?TP-(\d+)(?:\*\*)?([^:]*):(?=\s|$)"),
}
_R_REF = re.compile(r"\bR-(\d+)\b")


def _definition(line: str) -> tuple[str, int, str] | None:
    """Return (kind, number, cover-clause text) when the line defines an
    R- or TP- entry. The cover clause is empty for requirements."""
    for kind, pattern in _DEF_PATTERNS.items():
        match = pattern.match(line)
        if match:
            clause = match.group(2) if match.lastindex and match.lastindex >= 2 else ""
            return kind, int(match.group(1)), clause
    return None


def _parse(text: str) -> tuple[dict, list, list]:
    """Scan the spec once. Returns (requirements, items, problems).

    requirements maps number -> first definition line number.
    items is a list of (number, line number, covered requirement numbers).
    problems is a list of (line number, message) found while parsing.
    """
    lines = text.splitlines()
    requirements: dict[int, int] = {}
    items: list[tuple[int, int, set[int]]] = []
    problems: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        found = _definition(line)
        if found is None:
            continue
        kind, number, clause = found
        line_no = index + 1
        if kind == "R":
            if number in requirements:
                problems.append(
                    (
                        line_no,
                        f"R-{number} is defined twice "
                        f"(first at line {requirements[number]})",
                    )
                )
            else:
                requirements[number] = line_no
            continue
        # Coverage comes only from the cover clause on this definition
        # line. Wrapped prose and swallowed adjacent lines never count.
        covered = {int(ref) for ref in _R_REF.findall(clause)}
        if number in [item[0] for item in items]:
            problems.append((line_no, f"TP-{number} is defined twice"))
        items.append((number, line_no, covered))
    return requirements, items, problems


def _check_text(text: str) -> tuple[list, str]:
    """All problems in one spec, plus a one-line summary when it passes."""
    requirements, items, problems = _parse(text)
    if not requirements:
        problems.append((1, "no requirements found (expected lines like 'R-1: ...')"))
    if not items:
        problems.append(
            (
                1,
                "no test-plan items found (expected lines like "
                "'TP-1 (covers R-1): ...')",
            )
        )
    covered_by: dict[int, int] = {}
    for number, line_no, covered in items:
        if not covered:
            problems.append(
                (
                    line_no,
                    f"TP-{number} names no requirement (write "
                    f"'(covers R-<n>)' between the id and the colon)",
                )
            )
        for ref in sorted(covered):
            if ref not in requirements:
                problems.append(
                    (
                        line_no,
                        f"TP-{number} names R-{ref}, which is not a "
                        f"requirement of this spec",
                    )
                )
            covered_by.setdefault(ref, number)
    for ref in sorted(requirements):
        if ref not in covered_by:
            problems.append(
                (requirements[ref], f"R-{ref} has no test-plan item covering it")
            )
    problems.sort(key=lambda problem: problem[0])
    summary = (
        f"{len(requirements)} requirements, {len(items)} test-plan "
        f"items, every requirement covered"
    )
    return problems, summary


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Check that every R- requirement in a PM spec is covered "
        "by a TP- test-plan item, and every TP- item names a "
        "requirement that exists."
    )
    parser.add_argument("specs", nargs="+", type=Path, help="spec files to check")
    args = parser.parse_args(argv)
    failed = False
    for spec in args.specs:
        try:
            text = spec.read_text(encoding="utf-8-sig")
        except OSError as exc:
            print(f"FAIL {spec}:0: unreadable: {exc}", file=sys.stderr)
            failed = True
            continue
        problems, summary = _check_text(text)
        if problems:
            failed = True
            for line_no, message in problems:
                print(f"FAIL {spec}:{line_no}: {message}", file=sys.stderr)
        else:
            print(f"OK {spec}: {summary}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
