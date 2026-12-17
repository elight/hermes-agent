#!/usr/bin/env python3
"""Drift audit: deployed requests-room validator vs this repo's pinned fixture.

The send-time gate in ``plugins/approvals/matrix_requests/format_gate.py`` is a
vendored port of ``skills/requests-room/scripts/validate_request.py``
(elight/hermes-reconciler, deployed to ``<hermes home>/shared-skills/``).
``tests/plugins/test_matrix_requests_format_gate.py`` pins vendored-vs-fixture
semantics in CI; this script closes the other axis ON A BOX (the test suite may
not touch the live hermes home):

    sha256(deployed validate_request.py) == sha256(tests/fixtures/.../validate_request.py.fixture)

The fixture carries a ``.py.fixture`` suffix on purpose: it is pinned DATA
(byte-identical authority code we must not edit, not even to add a
``# health: allow`` comment), so it stays out of the repo's Python lint sweep.

Any mismatch means the reconciler copy changed: re-vendor format_gate.py and
refresh the fixture per tests/fixtures/requests-room/README.md.

Exit codes: 0 aligned (or no deployed copy on this box: the gate is vendored
and enforces regardless); 2 drift detected.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plugins.approvals.matrix_requests import format_gate

FIXTURE = (Path(__file__).resolve().parents[1]
           / "tests" / "fixtures" / "requests-room" / "validate_request.py.fixture")


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check() -> tuple[int, str]:
    if not FIXTURE.is_file():
        return 2, f"BUG: pinned fixture missing: {FIXTURE}"
    fixture_sha = sha256_of(FIXTURE)
    deployed = format_gate.shared_skill_script_path()
    if not deployed:
        return 0, ("NOTE: no deployed validate_request.py on this box "
                   "(shared-skills not installed here); the vendored gate "
                   "still enforces at send time")
    deployed_sha = sha256_of(Path(deployed))
    if deployed_sha == fixture_sha:
        return 0, f"ALIGNED: deployed copy matches the pinned fixture ({fixture_sha[:12]})"
    return 2, ("DRIFT: deployed validator differs from the pinned fixture\n"
               f"  deployed: {deployed} {deployed_sha}\n"
               f"  fixture:  {FIXTURE} {fixture_sha}\n"
               "  fix: re-vendor format_gate.py + refresh the fixture "
               "(tests/fixtures/requests-room/README.md)")


def main() -> int:
    code, message = check()
    print(message)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
