"""Deterministic verdict classification for REQUESTS-channel threads.

Evan's rule 3: ONLY an explicit verdict (approve/deny/go/no family) acts; a
counter-question keeps the ❓. "Prose that merely contains a verdict word is
not a verdict" — so this is exact-form or leading-word matching with a hard
question guard, never substring search. Fail-closed: anything uncertain is a
question (keeps waiting), because an approval that fires on a misread is worse
than an approval that waits.

Ordering is the safety contract:
 1. empty / no word-shaped tokens            -> question
 2. a literal '?' anywhere in the raw text   -> question  ("no, why did it break?")
 3. an interrogative lead word ANYWHERE      -> question  ("go check what it touches")
 4. deny family (exact or leading word)      -> deny      (safe to honor eagerly)
 5. a conditional connective before an approve -> question ("yes but fix X first")
 6. approve family (exact, or leading word)  -> approve
 7. anything else                            -> question

The question guards deliberately outrank the deny family: a counter-question
that happens to open with "no" must keep the ❓ (Evan decision #3), and the
cost of treating a real deny as a question is only a longer wait.

This classifier is what acts for APPROVAL gates (the waiting thread is blocked
tool code and cannot reason). For clarify/card_decision ASKS it only produces
a hint: the originating agent makes the real judgment (rule 4) and closes its
own request.
"""
from __future__ import annotations

import re

# Whole-message exact forms (normalized: lowercased, token-punct-stripped).
_APPROVE_EXACT = frozenset({
    "approve", "approved", "approve it", "i approve", "approval granted",
    "yes", "y", "ok", "okay", "k", "go", "go ahead", "go for it",
    "allow", "allowed", "allow it", "yes go", "yes go ahead", "proceed",
    "do it", "ship it", "lgtm", "thumbs up", "affirmative", "go now",
})
_DENY_EXACT = frozenset({
    "deny", "denied", "no", "n", "nope", "nah", "no go", "no way", "dont",
    "don't", "don t", "do not", "deny it", "stop", "halt", "block", "blocked",
    "reject", "rejected", "declined", "negative", "not now", "no thanks",
})
# Leading-word forms carry a trailing reason: "deny: not this way", "no, use X".
# Deliberately conservative: weak forms ("dont", "nope") are exact-only, so an
# ambiguous multi-word message stays a question and keeps waiting.
_DENY_LEAD = ("deny", "denied", "reject", "rejected", "stop", "halt", "block",
              "blocked", "decline", "declined", "no")
# Two-word lead-ins that disambiguate: "do it" approves, "do not ..." denies.
_APPROVE_LEAD_2 = ("do it",)
_DENY_LEAD_2 = ("do not", "don t", "don't", "dont", "not now")
# "go" is an approval only toward the flagged action: "go ahead/for it/now".
# Bare "go <verb>" is an instruction (go check the logs), not consent.
_GO_OK_NEXT = ("ahead", "for", "now")
# Approve lead words whose multi-word form is safe because the words themselves
# only appear in verdict speech ("yes ...", "approve ..."). "go" is NOT here —
# it rides _GO_OK_NEXT instead.
_APPROVE_LEAD = ("approve", "approved", "proceed", "yes")
# An interrogative lead ANYWHERE in the message makes the whole message a
# question (rule 3's counter-question case, including mid-sentence probes).
_QUESTION_LEAD = ("who", "what", "when", "where", "why", "how", "which",
                  "is", "are", "was", "were", "does", "can", "could",
                  "should", "would", "will", "any", "explain", "show",
                  "tell", "check", "wait", "hold")
_QUESTION_PHRASES = (("do", "we"), ("do", "you"))
# Conditional connective: an approve chained to an unmet condition is a
# question — the agent must satisfy and re-ask, never assume the held.
_CONDITIONAL_WORDS = frozenset({
    "but", "if", "unless", "provided", "only", "after", "once", "when",
    "later", "tomorrow", "maybe", "perhaps", "eventually",
})
_CONDITIONAL_PHRASE = ("as", "long", "as")
# An approve carrying one of these words ASKS the host for the wider scope.
_ALWAYS_WORDS = ("always", "permanent", "permanently", "every time",
                 "all future", "forever")
_SESSION_WORDS = ("session", "this session")

_WORD_RE = re.compile(r"[^\s]+")
# Keep letters/digits and the apostrophe ("don't" is one word); strip commas,
# colons, periods, emoji-shaped noise and CJK punctuation from token edges.
_KEEP_RE = re.compile(r"[^\w'’]+", re.UNICODE)


def _tokenize(text: str) -> list[str]:
    toks = []
    for raw in _WORD_RE.findall((text or "").strip().lower()):
        tok = _KEEP_RE.sub("", raw).strip("'’")
        if tok and any(ch.isalnum() for ch in tok):
            toks.append(tok)
    return toks


def normalize(text: str) -> str:
    return " ".join(_tokenize(text))


def _has_phrase(toks: list[str], phrase: tuple[str, ...]) -> bool:
    n = len(phrase)
    want = list(phrase)
    return any(toks[i:i + n] == want for i in range(len(toks) - n + 1))


def classify_verdict(text: str) -> tuple[str, str | None]:
    """Return ``(kind, requested_scope)``.

    kind is ``"approve"``, ``"deny"`` or ``"question"``. requested_scope is
    ``"always"`` / ``"session"`` when an approval verdict explicitly asks for
    the wider scope, else ``None`` (meaning: plain once).
    """
    toks = _tokenize(text)
    if not toks:
        return "question", None
    norm = " ".join(toks)

    scope = None
    if any(w in norm for w in _ALWAYS_WORDS):
        scope = "always"
    elif any(w in norm for w in _SESSION_WORDS):
        scope = "session"

    if "?" in (text or ""):
        return "question", None
    if any(t in _QUESTION_LEAD for t in toks) \
            or any(_has_phrase(toks, p) for p in _QUESTION_PHRASES):
        # Evan counter-asking ("no, why did it break?", "go check what it
        # touches") keeps the ❓ and the wait alive.
        return "question", None

    first = toks[0]
    if norm in _DENY_EXACT or _starts_two(toks, _DENY_LEAD_2) \
            or first in _DENY_LEAD:
        return "deny", None

    if norm in _APPROVE_EXACT or _starts_two(toks, _APPROVE_LEAD_2) \
            or first in _APPROVE_LEAD \
            or (first == "go" and len(toks) > 1 and toks[1] in _GO_OK_NEXT):
        if any(t in _CONDITIONAL_WORDS for t in toks) \
                or _has_phrase(toks, _CONDITIONAL_PHRASE):
            return "question", None  # "yes but fix X", "approve if backup"
        return "approve", scope
    return "question", None


def _starts_two(toks: list[str], forms) -> bool:
    for form in forms:
        parts = form.split(" ")
        if toks[:len(parts)] == parts:
            return True
    return False


def verdict_label(kind: str) -> str:
    return {"approve": "APPROVE", "deny": "DENY"}.get(kind, "question")
