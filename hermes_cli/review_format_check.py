#!/usr/bin/env python3
"""Reference checker for the reviewer comment format (spec v2.0).

Canonical spec: REVIEWER_COMMENT_FORMAT.md (kanban card t_a15f7e2f; ships as
docs/reviewer-comment-format.md in elight/hermes-agent). This file implements
section 1.5 of that spec and nothing else: shape checking of one comment body,
no repo access, no LLM, no deletions. The review auditor (card t_1f2a243c,
"Reviewer fan-out and review auditor" -- the plain-Python program that decides
whether each reviewer report counts) may vendor or import this module.

Spec v2.0 (kanban card t_80a878f7, principal-engineer ruling 2026-12-05)
renamed the reviewer severity ladder to the shared one-scale words
(major / moderate / minor / critical; `pass` stays the product manager's
spec-check word). The shape rules, decision D2, and the error codes are
unchanged. The old words must-fix / should-fix / nit are dead on the wire:
the auditor must treat a comment carrying one as E_FINDING and retry.

Usage:
    review_format_check.py --self-test
    review_format_check.py --author PROFILE --body-file FILE
    echo BODY | review_format_check.py --author PROFILE
Exit code: 0 = valid (counted), 1 = invalid (reviewer death -> retry),
2 = bad usage. --self-test exits 0 only if every spec example classifies right.
"""
from __future__ import annotations

import argparse
import re
import sys

# Spec section 1.1. Profile charset is Hermes' own validator
# (hermes_cli/service_manager.py: _VALID_PROFILE_RE).
PROFILE = r"[a-z0-9][a-z0-9_-]*"
PATH = r"[A-Za-z0-9][A-Za-z0-9._/-]*"
# Spec v2.0 shared ladder (principal-engineer ruling 2026-12-05). `pass` is
# deliberately absent: it is the product manager's spec-check verdict word,
# never a reviewer finding word. This tuple is the single source of truth --
# tests, prompts, and the auditor import it rather than restating the list.
SEVERITIES = ("major", "moderate", "minor", "critical")

TAG_RE = re.compile(rf"^\[(?P<profile>{PROFILE})\](?: (?P<summary>[^\n]*))?$")
# Severity is the LAST space-separated token (decision D2); comment prose that
# ends in a severity word becomes that severity (spec section 1.3).
FINDING_RE = re.compile(
    rf"^FINDING: (?P<path>{PATH})#L(?P<start>\d+)-L(?P<end>\d+) "
    rf"(?P<comment>.+) (?P<severity>{'|'.join(SEVERITIES)})$"
)
FINDING_PREFIX = "FINDING:"
NO_FINDINGS_TAIL = "No findings."


def check_comment(body: str, author: str) -> list[str]:
    """Return the error codes for one comment; [] means it counts."""
    errors: list[str] = []
    lines = body.split("\n")
    m = TAG_RE.match(lines[0] if lines else "")
    if not m:
        return ["E_TAG"]
    if m.group("profile") != author:
        errors.append("E_AUTHOR")
    if body.strip() == f"[{author}] {NO_FINDINGS_TAIL}":
        return errors  # spec section 1.2, exact-match no-findings report
    finding_lines = [ln for ln in lines if ln.startswith(FINDING_PREFIX)]
    if not finding_lines:
        errors.append("E_NO_REPORT")
    for ln in finding_lines:
        fm = FINDING_RE.match(ln)
        if not fm:
            errors.append(f"E_FINDING {ln!r}")
        elif int(fm["start"]) > int(fm["end"]):
            errors.append(f"E_RANGE {ln!r}")
    return errors


def parse_findings(body: str) -> list[dict]:
    """Extract well-formed findings (for verdict logic / humans)."""
    out = []
    for ln in body.split("\n"):
        if ln.startswith(FINDING_PREFIX):
            fm = FINDING_RE.match(ln)
            if fm:
                out.append(
                    {
                        "path": fm["path"],
                        "start": int(fm["start"]),
                        "end": int(fm["end"]),
                        "comment": fm["comment"],
                        "severity": fm["severity"],
                    }
                )
    return out


# -- self-test: every example from spec sections 2 and 3, verbatim ------------
# (name, author, body, expected_error_code_prefixes); [] expected == must be valid.
EXAMPLES: list[tuple[str, str, str, list[str]]] = [
    (
        "v1 principal-engineer",
        "principal-engineer",
        '[principal-engineer] Review of the dispatch retry change, callers-first pass.\n'
        "FINDING: hermes_cli/kanban_db_dispatch.py#L2147-L2150 _force_load_skill mutates the shared skill registry instead of a per-run copy, so concurrent reviews cross-load skills; violates Single Responsibility — the claim path should ask, not mutate. major\n"
        "FINDING: hermes_cli/kanban_db_dispatch.py#L2224-L2230 the comment says ready and review loops share one budget but nothing enforces it; extract a named Budget class (Extract Class). moderate",
        [],
    ),
    (
        "v2 architect2",
        "architect2",
        "[architect2]\n"
        "FINDING: plugins/kanban/service.py#L88-L104 this re-implements per-profile lock files; hermes_cli/update_lock.py#L595-L620 already solves profile-scoped locking and is used by two other callers — adopt that precedent (Don't Repeat Yourself) or justify in a comment. moderate",
        [],
    ),
    (
        "v3 correctness",
        "correctness",
        '[correctness] Card: "retry 3 times at 3/9/27s". Code:\n'
        "FINDING: hermes_cli/review_auditor.py#L140-L152 delay factor is 2 (3s, 6s, 12s), card and spec say factor 3 (3s, 9s, 27s); the retry schedule is wrong for every retry. major",
        [],
    ),
    (
        "v4 test",
        "test",
        "[test]\n"
        "FINDING: tests/test_review_auditor.py#L201-L218 no test feeds an author/tag mismatch comment; E_AUTHOR has zero coverage and would regress silently. moderate\n"
        "FINDING: tests/test_review_auditor.py#L220-L235 test_accept_valid passes the same string on pre- and post-change code (body with no findings predates this change), so it cannot fail on broken code — assert against the old parser's failure too. major",
        [],
    ),
    ("v5 no-findings", "test", "[test] No findings.", []),
    (
        "v6 critical (spec v2.0)",
        "correctness",
        "[correctness]\n"
        "FINDING: hermes_cli/kanban_db.py#L88-L95 the migration rewrites the status column in place with no backup and no rollback path; a crash mid-migration loses card state. critical",
        [],
    ),
    (
        "i1 unbracketed tag",
        "correctness",
        "correctness: found two issues\nFINDING: src/a.py#L1-L2 bad major",
        ["E_TAG"],
    ),
    (
        "i2 forged signature",
        "correctness",
        "[test]\nFINDING: src/a.py#L1-L2 bad major",
        ["E_AUTHOR"],
    ),
    ("i3 bare tag", "test", "[test]", ["E_NO_REPORT"]),
    (
        "i4 missing severity",
        "test",
        "[test]\nFINDING: src/a.py#L1-L2 bad",
        ["E_FINDING"],
    ),
    (
        "i5 no line anchor",
        "test",
        "[test]\nFINDING: src/a.py bad, see lines 1-2, major",
        ["E_FINDING"],
    ),
    (
        "i6 inverted range",
        "test",
        "[test]\nFINDING: src/a.py#L2-L1 inverted range, minor",
        ["E_RANGE"],
    ),
    (
        "i7 wrapped finding",
        "test",
        "[test]\nFINDING: src/a.py#L5-L5 the cache key ignores the profile name\nso two profiles collide moderate",
        ["E_FINDING"],
    ),
    ("i8 chatty no-findings", "test", "[test] LGTM. No findings.", ["E_NO_REPORT"]),
    (
        "i9 uppercase severity",
        "test",
        "[test]\nFINDING: src/a.py#L1-L2 wrong MAJOR",
        ["E_FINDING"],
    ),
    (
        "i10 absolute path",
        "test",
        "[test]\nFINDING: /abs/src/a.py#L1-L2 path from repo root required minor",
        ["E_FINDING"],
    ),
    (
        "i11 retired ladder word (spec v2.0)",
        "test",
        "[test]\nFINDING: src/a.py#L1-L2 still filed with the retired word must-fix",
        ["E_FINDING"],
    ),
    (
        "i12 pass is not a reviewer word (spec v2.0)",
        "test",
        "[test]\nFINDING: src/a.py#L1-L2 nothing is wrong pass",
        ["E_FINDING"],
    ),
]


def _self_test() -> int:
    failures = 0
    for name, author, body, expected in EXAMPLES:
        errors = check_comment(body, author)
        codes = [e.split(" ", 1)[0] for e in errors]
        if not expected:
            ok = codes == []
        else:
            ok = len(codes) >= len(expected) and all(
                c.startswith(e.split(" ", 1)[0]) for c, e in zip(codes, expected)
            )
        status = "PASS" if ok else "FAIL"
        if not ok:
            failures += 1
        print(f"{status}  {name}: expected={expected or ['(valid)']} got={codes or ['(valid)']}")
    total = len(EXAMPLES)
    print(f"\n{total - failures}/{total} examples classify as the spec says.")
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--author", help="recorded task_comments.author for this comment")
    ap.add_argument("--body-file", help="file holding the comment body; default: stdin")
    ns = ap.parse_args(argv)
    if ns.self_test:
        return _self_test()
    if not ns.author:
        ap.print_usage(sys.stderr)
        return 2
    raw = open(ns.body_file, encoding="utf-8-sig").read() if ns.body_file else sys.stdin.read()
    errors = check_comment(raw, ns.author)
    for e in errors:
        print(e)
    print("VALID (counts)" if not errors else f"INVALID ({len(errors)} error(s)); reviewer death -> retry")
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
