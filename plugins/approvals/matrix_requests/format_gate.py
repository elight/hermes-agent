"""Server-side format gate for REQUESTS-room request roots.

Evan's ruling of 2026-12-06 makes the request anatomy a gate, not a
convention: ``requests_post`` refuses to send a root body that fails the
validator, so a malformed ask never reaches the room. The check logic here is
a vendored port of the repo-truth script:

    skills/requests-room/scripts/validate_request.py   (elight/hermes-reconciler)

deployed to ``<hermes home>/shared-skills/requests-room/scripts/``. The vendored
copy keeps send-time behaviour deterministic (no dependency on what happens to
be installed on the host); ``tests/plugins/test_matrix_requests_format_gate.py``
holds the drift guard: term tables and whole-corpus verdicts must match the
deployed script whenever one exists, so a reconciler-side edit that reaches a
box reddens CI on that box's test run.

Only the mechanical half is linted here. The humanizer prose pass (voice,
rhythm, plain language) stays agent-side per the humanize-outbound-messages
skill; a PASS from this gate means "nothing mechanically wrong", not "this
reads like a human wrote it".
"""
from __future__ import annotations

import os
import re
from pathlib import Path

EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF"
    "\U0001F900-\U0001F9FF\uFE0F\u200D]"
)
BULLET_HEADER = re.compile(r"^\s*[-*•]\s+\*\*[^*]+\*\*[\s]*:")
QUOTED_SPAN = re.compile(r"“[^“”]*”|\"[^\"]*\"")

FAIL_TERMS = [
    # humanizer pattern 7 (high-frequency AI words) + marketing cliches
    ("delve", r"\bdelv\w*"),
    ("pivotal", r"\bpivotal\b"),
    ("testament", r"\btestament\b"),
    ("showcase", r"\bshowcas\w*"),
    ("underscore", r"\bunderscor\w*"),
    ("vibrant", r"\bvibrant\b"),
    ("tapestry", r"\btapestry\b"),
    ("interplay", r"\binterplay\b"),
    ("garner", r"\bgarner\w*"),
    ("intricate", r"\bintricac\w*"),
    ("crucial", r"\bcrucial\w*"),
    ("foster", r"\bfoster\w*"),
    ("seamless", r"\bseamless\w*"),
    ("holistic", r"\bholistic\w*"),
    ("align with", r"\balign\w* with\b"),
    ("at the end of the day", r"at the end of the day"),
    ("in a world where", r"in a world where"),
    ("moving forward", r"\bmoving forward\b"),
    ("circle back", r"\bcircle back\b"),
    ("deep dive", r"\bdeep[- ]div\w*"),
    ("game-changer", r"\bgame[- ]changer\b"),
    ("double down", r"\bdouble[- ]down\w*"),
    ("lean into", r"\blean into\b"),
    ("make no mistake", r"make no mistake"),
    ("let me be clear", r"let me be clear"),
    # pattern 20 (chatbot correspondence artifacts)
    ("hope this helps", r"hope this helps"),
    ("let me know", r"let me know"),
    ("of course!", r"\bof course!"),
    ("certainly!", r"\bcertainly!"),
    ("you're absolutely right", r"you.?re absolutely right"),
    ("would you like", r"would you like"),
    # pattern 28 (signposting)
    ("signposting", r"\blet.?s (dive|explore|break (this )?down|look at)\b"),
    ("signposting", r"here.?s what you need to know"),
    ("signposting", r"without further ado"),
    # pattern 27 (persuasion tropes)
    ("persuasion trope", r"\bat its core\b"),
    ("persuasion trope", r"the real question is"),
    ("persuasion trope", r"what really matters"),
    ("persuasion trope", r"the heart of the matter"),
    ("persuasion trope", r"\bfundamentally\b"),
    # pattern 34 (reassurance kickers)
    ("reassurance kicker", r"and that.?s (okay|fine|perfectly fine)"),
    ("reassurance kicker", r"\bno shame in\b"),
    ("reassurance kicker", r"you.?re not alone"),
    ("reassurance kicker", r"completely normal"),
    ("reassurance kicker", r"nothing wrong with that"),
    # pattern 8 (copula avoidance)
    ("copula avoidance", r"\b(serves|stands|functions|doubles|acts) as\b"),
    ("copula avoidance", r"\bboasts\b"),
    # pattern 33 (sentence-opener tics)
    ("opener tic", r"^\s*(Additionally|Moreover|Furthermore|Interestingly|"
                    r"Importantly|Notably|Crucially|Essentially|Ultimately)[,\s]"),
    ("opener tic", r"^\s*(So|Look|Honestly|Frankly),"),
    # pattern 9 (negative parallelism)
    ("negative parallelism", r"\bnot (just|merely|only)\b[^.\n]*\bbut\b"),
    # pattern 22 (sycophancy)
    ("sycophancy", r"great question"),
    ("sycophancy", r"excellent point"),
]

WARN_TERMS = [
    ("AI vocabulary", r"\blandscape\b"),
    ("AI vocabulary", r"\bhighlight\w*"),
    ("AI vocabulary", r"\benduring\b"),
    ("AI vocabulary", r"\benhanc\w*"),
    ("AI vocabulary", r"\blembrac\w*"),
    ("hedge", r"\bit could be argued\b"),
    ("hedge", r"\bvarious\b"),
]

CARD_REF = re.compile(r"t_[0-9a-f]{6,}|PR\s*#?\d+|#\d{2,}")
MENTION = re.compile(r"@[\w.-]+:[\w.-]+")


REL_SCRIPT = Path("shared-skills") / "requests-room" / "scripts" / "validate_request.py"


def shared_skill_script_path() -> str:
    """Repo-truth validator deployed on this box, or \"\" when none is found.

    Override with ``REQUESTS_VALIDATOR_SCRIPT`` for tests and drift audits.
    Candidates cover a faked lane home (runner lanes set HERMES_HOME) and the
    real OS-account home, so the drift guard sees the fleet-deployed copy no
    matter which lane runs the suite.
    """
    override = os.environ.get("REQUESTS_VALIDATOR_SCRIPT", "").strip()
    if override:
        # A non-existent override is "not deployed", not a path to a script.
        return override if Path(override).is_file() else ""
    from . import registry  # local import: registry owns hermes-home resolution

    homes = [registry.home()]
    try:
        import pwd

        if hasattr(os, "getuid"):  # POSIX-only lookup; Windows keeps the lane home
            account = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".hermes"  # windows-footgun: ok (guarded by hasattr above)
            if account not in homes:
                homes.append(account)
    except (ImportError, KeyError, AttributeError):  # Windows / weird passwd entries
        pass
    for home in homes:
        path = home / REL_SCRIPT
        if path.is_file():
            return str(path)
    return ""


def numbered_prose(text: str) -> list[tuple[int, str]]:
    """(line_no, line) for prose lines: outside fences, code spans and quoted spans."""
    out, in_fence = [], False
    for i, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        line = re.sub(r"`[^`\n]+`", "`code`", line)
        line = QUOTED_SPAN.sub("''", line)
        out.append((i, line))
    return out


def _lint_line(n: int, line: str, fails: list[str], warns: list[str]) -> None:
    if m := re.search(r"[—–]", line):
        fails.append(f"line {n}: em/en dash '{m.group(0)}' (use comma, period, or hyphen)")
    if m := re.search(r"[“”‘’]", line):
        fails.append(f"line {n}: curly quote '{m.group(0)}' (straight quotes only)")
    if m := EMOJI.search(line):
        fails.append(f"line {n}: emoji '{m.group(0)}' (pattern 18)")
    if BULLET_HEADER.match(line):
        fails.append(f"line {n}: bolded inline header bullet (pattern 16)")
    for name, pat in FAIL_TERMS:
        if m := re.search(pat, line, flags=re.IGNORECASE | re.MULTILINE):
            fails.append(f"line {n}: {name}: '{m.group(0).strip()}'")
    for name, pat in WARN_TERMS:
        if m := re.search(pat, line, flags=re.IGNORECASE):
            warns.append(f"line {n}: {name}: '{m.group(0).strip()}'")
    if re.match(r"^\s*#{1,6}\s", line):
        words = re.findall(r"\b\w+", re.sub(r"^#+\s*", "", line))
        caps = [w for w in words if w[:1].isupper()]
        if words and len(caps) / len(words) > 0.7:
            warns.append(f"line {n}: Title Case heading (pattern 17)")


def validate(text: str) -> tuple[list[str], list[str]]:
    """Return ``(fails, warns)`` for a request body, same messages and order
    as the canonical ``validate_request.py``. Fails block the send; warns are
    advice that travels through in the tool result."""
    fails: list[str] = []
    warns: list[str] = []

    body_lines = text.splitlines()
    first = next((l for l in body_lines if l.strip()), "")
    if not MENTION.search(first):
        fails.append("line 1 does not name the authority (@user:host)")

    prose = numbered_prose(text)
    joined = "\n".join(l for _, l in prose)
    for label in ("What", "Why", "Cost"):
        ok = False
        for m in re.finditer(rf"^{label}(?:[^:\n]{{0,40}})?:", joined, flags=re.IGNORECASE | re.MULTILINE):
            seg = m.group(0).rstrip(":")
            # "What it costs:" is a Cost line wearing a What hat
            if label == "What" and re.search(r"\bcosts?\b", seg, flags=re.IGNORECASE):
                continue
            ok = True
            break
        if not ok:
            fails.append(f"no '{label}:' line (the anatomy template; the whole "
                         "point is Evan can spot WHAT and WHY at a glance)")

    for n, line in prose:
        _lint_line(n, line, fails, warns)

    if not CARD_REF.search(text):
        warns.append("no card id (t_xxxx) or PR number anywhere in the body")

    return fails, warns
