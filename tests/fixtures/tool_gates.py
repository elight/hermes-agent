"""Host-binary gates for tests that drive an external tool in a full-suite lane.

Doctrine (see ``tests/ci/test_e2e_tmux_required.py``): a skip is green over zero coverage. On a
developer box a missing binary may skip, but in a CI run it must fail — every
full-suite runner promises to run the tests that call this: the canonical
``scripts/run_tests.sh`` (which forwards ``CI``), and since 2026-12-15
(t_7c616cfd, the repo left per-PR CI) the daily changed-tests digest on
direwolf and the weekly full-suite run on gozer. Each commits to the binaries
those tests need (the old upstream ``test`` job installed pnpm and its image
shipped tmux; the fleet runners carry the same pins).
"""

from __future__ import annotations

import os
import shutil

import pytest


def require_tool(binary: str, why: str) -> str:
    """Return the resolved path to *binary*; skip without it, except under CI, where it fails.

    Call it as the first statement of the test (or in its fixture). *why*
    names the lane contract the binary belongs to and appears in the CI
    failure message.
    """
    path = shutil.which(binary)
    if path is not None:
        return path
    if os.environ.get("CI"):
        pytest.fail(f"{binary} missing in a CI run ({why}): install it in the job")
    pytest.skip(f"needs {binary}")
    raise AssertionError("unreachable: pytest.skip always raises")
