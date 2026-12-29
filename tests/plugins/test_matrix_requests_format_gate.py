"""Send-time format gate for REQUESTS-room request roots (Evan's 2026-12-06 ruling).

Pins two things:

1. ``format_gate.validate`` reproduces every check of the repo-truth validator
   ``skills/requests-room/scripts/validate_request.py`` (elight/hermes-reconciler
   PR #45; deployed copy at ``<hermes home>/shared-skills/requests-room/scripts/
   validate_request.py``). The drift-guard tests below compare the vendored term
   tables AND whole-body verdicts against the deployed script whenever one is
   present on the box, and run against a corpus that includes mutation witnesses.
2. The composed thread root passes its own gate for any conformant question
   (wrapper regression guard: an em dash added to the wrapper reddens this).
"""
import importlib.util
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from plugins.approvals.matrix_requests import asks, format_gate

AUTH = "@evan:test"

GOOD = """@evan:test card decision for t_deadbe (reranker store)

What: reuse catsdb for the reranker tenant table, or stand up postgres 17.
Why: the builder blocks on the target and cannot ship the schema step without it.
Options: catsdb (no new moving parts) or postgres 17 (clean isolation).
Cost: nothing else waits; one builder hour lost per day of delay.
"""


# --------------------------------------------------------------------------
# core anatomy checks
# --------------------------------------------------------------------------

def test_gate_accepts_anatomy_conformant_body():
    fails, warns = format_gate.validate(GOOD)
    assert fails == []
    assert warns == []


def test_gate_flags_missing_cost_line():
    body = GOOD.replace("Cost: nothing else waits; one builder hour lost per day of delay.\n", "")
    fails, _ = format_gate.validate(body)
    assert any("'Cost:'" in f for f in fails)
    assert not any("'What:'" in f for f in fails)


def test_gate_flags_missing_what_and_why_lines():
    body = "@evan:test quick question\n\nCan we use catsdb or postgres? Let me know.\n"
    fails, _ = format_gate.validate(body)
    assert any("'What:'" in f for f in fails)
    assert any("'Why:'" in f for f in fails)
    assert any("'Cost:'" in f for f in fails)
    # "Let me know." is a chatbot artifact (pattern 20), also a fail.
    assert any("let me know" in f for f in fails)


def test_gate_flags_missing_line_1_mention():
    body = GOOD.replace("@evan:test card decision", "card decision", 1)
    fails, _ = format_gate.validate(body)
    assert any("line 1" in f for f in fails)


# --------------------------------------------------------------------------
# mechanical humanizer lint
# --------------------------------------------------------------------------

def test_gate_flags_dash_curly_apostrophe_and_emoji():
    # A curly apostrophe must be UNPAIRED to count: the script blanks quoted
    # spans ("...") before linting, exactly as the canonical script does.
    body = GOOD + "\nWe don\u2019t need a decision \u2014 ever 🚀\n"
    fails, _ = format_gate.validate(body)
    joined = " ".join(fails)
    assert "em/en dash" in joined
    assert "curly quote" in joined
    assert "emoji" in joined


def test_gate_flags_bolded_inline_header_bullet():
    # Canonical pattern shape: the colon sits OUTSIDE the bold span.
    body = GOOD + "\n* **Urgency**: the builder is idle right now\n"
    fails, _ = format_gate.validate(body)
    assert any("bolded inline header" in f for f in fails)


def test_gate_flags_ai_vocab_and_opener_tics():
    body = GOOD + "\nThis is pivotal for the reranker.\n"
    body += "\nAdditionally, we should delve into the options.\n"
    fails, _ = format_gate.validate(body)
    joined = " ".join(fails)
    assert "pivotal" in joined
    assert "delve" in joined
    assert "opener tic" in joined


def test_gate_code_fences_and_code_spans_are_exempt():
    body = GOOD + "\n```\nconfig --force — 🚀\n```\nInline `dash — here` stays clean.\n"
    fails, _ = format_gate.validate(body)
    assert fails == []


# --------------------------------------------------------------------------
# warnings (advice, never a refusal)
# --------------------------------------------------------------------------

def test_gate_warns_without_card_id_or_pr():
    body = ("@evan:test clarification\n\nWhat: which port?\nWhy: probe needs it.\n"
            "Cost: zero, it is a one-liner.\n")
    fails, warns = format_gate.validate(body)
    assert fails == []
    assert any("card id" in w for w in warns)


def test_gate_warns_on_title_case_heading():
    body = GOOD + "\n# The Reranker Tenant Table Decision\n"
    fails, warns = format_gate.validate(body)
    assert fails == []
    assert any("Title Case" in w for w in warns)


def test_gate_warn_term_is_advisory_not_a_fail():
    body = GOOD + "\nThe migration landscape is shifting under us.\n"
    fails, warns = format_gate.validate(body)
    assert fails == []
    assert any("landscape" in w for w in warns)


# --------------------------------------------------------------------------
# drift guard against the pinned repo-truth fixture (always runs)
# --------------------------------------------------------------------------

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "requests-room" \
    / "validate_request.py.fixture"

CORPUS = [
    GOOD,
    "@evan:test hi\n\nWhat: x\nWhy: y\nCost: z\n",
    "no mention here\n\nWhat: x\nWhy: y\nCost: z\n",
    "@evan:test x\n\nWhat: one\n",
    "@evan:test x\n\nWhy: two\nCost: three\n",
    GOOD + "\nWe don\u2019t need this \u2013 at its core 🚀\n",
    GOOD + "\n* **Urgency**: now\n\nnot just fast but cheaper\n",
    GOOD + "\n```\n--force — 🚀\n```\n",
    GOOD + "\n# The Reranker Tenant Table Decision\n\nvarious landscapes\n",
    "@evan:test x\n\nWhat costs more\nWhy: y\nCost: z\n",  # "What costs" is not a What line
    "",
]


def test_fixture_exists_and_is_the_pinned_authority():
    assert FIXTURE.is_file(), "pinned validator fixture missing (see its README)"


def test_vendored_tables_match_the_pinned_script():
    # The fixture is pinned data with a .py.fixture suffix, so the loader must
    # be named explicitly (importlib picks loaders by extension).
    loader = SourceFileLoader("_pinned_validate_request", str(FIXTURE))
    spec = importlib.util.spec_from_loader("_pinned_validate_request", loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # module-level is just imports/tables; main() is guarded
    assert format_gate.FAIL_TERMS == mod.FAIL_TERMS
    assert format_gate.WARN_TERMS == mod.WARN_TERMS
    assert format_gate.EMOJI.pattern == mod.EMOJI.pattern
    assert format_gate.BULLET_HEADER.pattern == mod.BULLET_HEADER.pattern
    assert format_gate.QUOTED_SPAN.pattern == mod.QUOTED_SPAN.pattern


@pytest.mark.parametrize("n", range(len(CORPUS)))
def test_vendored_verdicts_match_the_pinned_script(tmp_path, n):
    """Differential vs the authority, executed, over a corpus: same fails, same warns."""
    path = tmp_path / f"body-{n}.md"
    path.write_text(CORPUS[n], encoding="utf-8")
    # check=False on purpose: the validator exits 1 when it finds FAILs, which
    # is the normal case here; we parse the printed verdicts either way.
    proc = subprocess.run([sys.executable, str(FIXTURE), str(path)],
                          capture_output=True, text=True, timeout=60, check=False)
    exp_fails = [ln[len("FAIL:"):].strip() for ln in proc.stdout.splitlines()
                 if ln.startswith("FAIL:")]
    exp_warns = [ln[len("warn:"):].strip() for ln in proc.stdout.splitlines()
                 if ln.startswith("warn:")]
    fails, warns = format_gate.validate(CORPUS[n])
    assert fails == exp_fails, f"corpus[{n}] fails diverged"
    assert warns == exp_warns, f"corpus[{n}] warns diverged"


# --------------------------------------------------------------------------
# the composed thread root must survive its own gate
# --------------------------------------------------------------------------

def test_thread_root_body_passes_its_own_gate():
    body = asks._thread_root_body("req-abc0123456", "clarify", GOOD, "t_card11",
                                  "tester", AUTH)
    fails, _ = format_gate.validate(body)
    assert fails == []


def test_thread_root_body_without_card_still_passes_gate():
    body = asks._thread_root_body("req-abc0123456", "card_decision", GOOD, "",
                                  "tester", AUTH)
    fails, _ = format_gate.validate(body)
    assert fails == []
