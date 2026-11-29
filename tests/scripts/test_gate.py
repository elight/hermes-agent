"""tools/gate's pure decision logic: lane classification, pytest-failure parsing, size math.

Red on base by construction: tools/gate does not exist on base, so importing the module
fails there (ImportError/FileNotFoundError at collection). Green on the change.
"""
import importlib.machinery
import importlib.util
import re
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[2] / "tools" / "gate"
_loader = importlib.machinery.SourceFileLoader("gate_mod", str(GATE))
_spec = importlib.util.spec_from_loader("gate_mod", _loader)
assert _spec is not None and _spec.loader is not None
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)  # import-safe: main() is __main__-guarded


@pytest.mark.parametrize(("path", "test"), [
    ("tests/a/test_b.py", True), ("a/tests/b.py", True), ("foo/test_bar.py", True),
    ("web/app.test.tsx", True), ("src/agent/loop.py", False), ("docs/readme.md", False),
])
def test_test_paths_are_classified(path, test):
    assert bool(gate.TEST_RE.search(path)) is test


@pytest.mark.parametrize(("path", "gen"), [
    ("uv.lock", True), ("pnpm-lock.yaml", True), ("web/dist/app.js", True),
    ("a.snap", True), ("tools/gate.py", False), ("docs/x.md", False),
])
def test_generated_paths_are_classified(path, gen):
    assert bool(gate.GEN_RE.search(path)) is gen


def test_pytest_summary_lines_become_test_id_and_exception_pairs():
    out = "\n".join([
        "FAILED tests/x/test_y.py::test_z - AssertionError: boom",
        "FAILED tests/x/test_y.py::test_w - Failed: (here)",
        "ERROR tests/x/test_broken.py - ImportError: no module",
        "1 passed, 3 failed in 1.0s",
    ])
    parsed = set()
    for line in out.splitlines():
        m = gate.FAIL_RE.match(line)
        if m:
            exc = re.match(r"([A-Za-z_][A-Za-z0-9_.]*)", (m.group(3) or "").strip())
            parsed.add((m.group(2), exc.group(1) if exc else "error"))
    assert parsed == {("tests/x/test_y.py::test_z", "AssertionError"),
                      ("tests/x/test_y.py::test_w", "Failed"),
                      ("tests/x/test_broken.py", "ImportError")}


def test_new_failure_is_head_pair_absent_from_base_and_preexisting_is_the_intersection():
    base = {("a::t1", "AssertionError"), ("b::t2", "ValueError")}
    head = {("a::t1", "AssertionError"), ("b::t2", "TypeError"), ("c::t3", "Failed")}
    assert head - base == {("b::t2", "TypeError"), ("c::t3", "Failed")}  # changed exc type is new
    assert head & base == {("a::t1", "AssertionError")}


def test_changed_lines_sum_excludes_test_and_generated_paths():
    numstat = "10\t0\ttools/f.py\n100\t5\ttests/test_f.py\n3\t0\tuv.lock"
    n = 0
    for ln in numstat.splitlines():
        parts = ln.split("\t", 2)
        if len(parts) == 3 and parts[0] != "-" and not gate.TEST_RE.search(parts[2]) and not gate.GEN_RE.search(parts[2]):
            n += int(parts[0]) + int(parts[1])
    assert n == 10


def test_default_lane_files_exist_in_the_repo():
    root = Path(__file__).resolve().parents[2]
    missing = [p for p in gate.DEFAULT_LANE if not (root / p).exists()]
    assert not missing, f"fallback lane entries must exist: {missing}"
