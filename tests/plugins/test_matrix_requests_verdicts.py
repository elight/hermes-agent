"""Verdict grammar for the REQUESTS channel (Evan's rule 3).

Only an explicit verdict acts; a counter-question keeps the ❓ and the wait.
The dangerous direction is a question or conditional misread as a verdict —
every case below that direction is a HARD requirement, not a preference.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_PLUGIN = Path(__file__).resolve().parents[2] / "plugins/approvals/matrix_requests"


def _load(name: str):
    pkg_name = "matrix_requests_under_test"
    if pkg_name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            pkg_name, _PLUGIN / "__init__.py",
            submodule_search_locations=[str(_PLUGIN)])
        mod = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = mod
        spec.loader.exec_module(mod)
    full = f"{pkg_name}.{name}"
    if full not in sys.modules:
        sub = importlib.util.spec_from_file_location(full, _PLUGIN / f"{name}.py")
        m = importlib.util.module_from_spec(sub)
        m.__package__ = pkg_name
        sys.modules[full] = m
        sub.loader.exec_module(m)
    return sys.modules[full]


verdicts = _load("verdicts")


@pytest.mark.parametrize("text", [
    "approve", "approved", "yes", "y", "ok", "go", "go ahead", "go for it",
    "proceed", "do it", "ship it", "lgtm", "affirmative", "yes go ahead",
    "allow it", "approve it", "go now",
])
def test_explicit_approvals_act(text):
    assert verdicts.classify_verdict(text)[0] == "approve"


@pytest.mark.parametrize("text", [
    "deny", "no", "nope", "no go", "stop", "halt", "reject", "denied",
    "deny: not this way", "no, use the other host", "do not", "not now",
])
def test_explicit_denials_act(text):
    assert verdicts.classify_verdict(text)[0] == "deny"


@pytest.mark.parametrize("text,scope", [
    ("approve always", "always"),
    ("yes, make this permanent", "always"),
    ("go ahead for this session", "session"),
])
def test_scope_words_only_ride_an_approve(text, scope):
    kind, got = verdicts.classify_verdict(text)
    assert kind == "approve" and got == scope


def test_scope_words_do_not_approve_on_their_own():
    assert verdicts.classify_verdict("always like this?")[0] == "question"


# ---------------------------------------------------------------- question
# Counter-questions MUST keep the ❓ (Evan design decision #3). These are the
# shapes Evan actually types while probing a request.

@pytest.mark.parametrize("text", [
    "no, why did it break?",          # deny-lead + question mark
    "yes, what does this touch?",     # approve-lead + question mark
    "what does this touch",           # question lead, no punctuation
    "can you say more",               # modal lead
    "wait, which card is this",       # wait lead
    "hold on — check what ports it opens",   # mid-message question lead
    "how long does it take",          # interrogative mid-message
    "approve if the backup finished",  # conditional approval = question
    "yes but fix the test first",      # qualified approval = question
    "yes, provided you add a rollback",
    "go check the logs first",         # imperative redirect, not approval
])
def test_questions_and_conditionals_never_act(text):
    assert verdicts.classify_verdict(text)[0] == "question", text


def test_empty_and_emoji_only_are_questions():
    for text in ("", "   ", "👍", "❓", "✅✅"):
        assert verdicts.classify_verdict(text)[0] == "question"


def test_prose_merely_containing_verdict_words_is_not_a_verdict():
    assert verdicts.classify_verdict(
        "the deploy script will approve the manifest and go") == ("question", None)


def test_decorated_verdict_still_acts():
    # An emoji decoration around an explicit verdict does not erase the word.
    assert verdicts.classify_verdict("✅ approve")[0] == "approve"
    assert verdicts.classify_verdict("👍 yes")[0] == "approve"


def test_conditional_words_match_whole_tokens_not_substrings():
    # "config" contains 'if'; "advance" contains 'once'. Whole-word matching
    # keeps a clean approval clean.
    assert verdicts.classify_verdict("approve the config change")[0] == "approve"
    assert verdicts.classify_verdict("proceed at once")[0] == "question"  # 'once' is a real word here


@pytest.mark.parametrize("text", [
    "yes later", "yes we can talk tomorrow", "maybe next time",
])
def test_deferral_words_never_act(text):
    assert verdicts.classify_verdict(text)[0] == "question"
