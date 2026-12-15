# Reviewer Comment Format — canonical spec v1.0

**Status:** canonical. Every reviewer skill and the review auditor (the plain-Python
checker that verifies reviewer reports on a kanban card — the kanban board is the
task board where agents pick up and hand off work) point at THIS file. If a skill
or the auditor disagrees with this file, the skill or auditor is wrong.

**Canonical home once shipped:** `docs/reviewer-comment-format.md` in the
`elight/hermes-agent` repo (Evan's fork of Hermes Agent, where the review auditor
code will live). Until shipped, the canonical copy is the attachment on kanban
card t_a15f7e2f ("Define shared reviewer comment format").

**Scope:** the shape of a reviewer's report comment on a kanban card. Four
reviewer roles post one comment each when a card enters the review lane:

| Role | Profile name (tag) | Notes |
|---|---|---|
| Architect 1 | `architect-a` | Live profile (Evan ruling 2026-12-04; was the tentative `principal-engineer`). Levi's `principal-engineer` is the decider seat, never a reviewer tag. |
| Architect 2 | `architect-b` | Live profile (same ruling; was `architect2`). If Evan renames it, only the tag changes, never the grammar. |
| Correctness | `correctness` | Live profile name, same rename rule. |
| Test | `test-viewer` | Renamed by Evan 2026-12-04 (`test` is a reserved Hermes profile name); same rule otherwise. |

The auditor is 100% code, no LLM (Evan's rule). A comment that fails any check
below counts as a reviewer death: the auditor retries that reviewer per the
fan-out card's retry schedule. A failing comment is never deleted; it just does
not count.

---

## 1. Grammar

The comment body is stored already stripped of leading/trailing whitespace
(`add_comment` in `hermes_cli/kanban_db.py` strips on insert), so the first
character of the stored body is the first non-whitespace character written.

### 1.1 First line — the name tag (rule E_TAG, E_AUTHOR)

The **first line** of the body starts with a square-bracketed profile name:

```
TAG_RE   = ^\[(?P<profile>[a-z0-9][a-z0-9_-]*)\](?: [^\n]*)?$
```

- The profile-name charset is exactly Hermes' own profile validator,
  `_VALID_PROFILE_RE = ^[a-z0-9][a-z0-9_-]*$` (`hermes_cli/service_manager.py:20`).
- After `]` the line may end, or contain a single space followed by any summary
  text (ignored by the auditor; a courtesy for humans).
- **E_AUTHOR:** the bracketed name must equal the comment's recorded `author`
  column (`task_comments` table, `hermes_cli/kanban_db.py#L887-L893`). A reviewer
  must never sign as another reviewer.
- The tag appears only as the start of line 1. Tags repeated later in the body
  are prose and ignored.

### 1.2 The no-findings comment (rule E_NO_REPORT, no-findings variant)

A reviewer with nothing to report posts **exactly** this one-line body and
nothing else — no summary, no prose, no trailing newline content:

```
[<profile>] No findings.
```

Mechanically: `body.strip() == "[" + author + "] No findings."`. Case-sensitive,
the final period is required, exactly one space between `]` and `No`. A
no-findings comment that adds explanation is **invalid** (E_NO_REPORT) — the
auditor treats it as a death and retries. If you have an explanation worth
giving, it is a finding: report it with a severity.

### 1.3 A finding (rule E_FINDING, E_RANGE)

One finding = exactly one line, prefix `FINDING: `, in this field order
(location, then comment, then severity — per the parent card):

```
FINDING_RE = ^FINDING: (?P<path>[A-Za-z0-9][A-Za-z0-9._/-]*)#L(?P<start>\d+)-L(?P<end>\d+) (?P<comment>.+) (?P<severity>must-fix|should-fix|nit)$
```

- **location** — GitHub line-range anchor, path from the **repo root**, POSIX
  separators, evaluated at the commit under review. `src/a.py#L10-L27`.
  A single-line finding uses the degenerate range: `src/a.py#L42-L42`.
- **comment** — free text, at least one non-space character, single line,
  500 characters or fewer (cap is guidance, not auditor-enforced). May contain
  anything except a newline. Because the severity is the **last** space-
  separated token, comment prose that ends in a severity word becomes that
  severity — do not end prose with `must-fix`, `should-fix` or `nit`.
- **severity** — exactly one of `must-fix`, `should-fix`, `nit`, lowercase,
  last token on the line.
- Separators are **exactly one ASCII space**. Two spaces, a tab, or a
  full-width colon fail the regex.
- **E_RANGE:** `start <= end` (cheap numeric check after the regex).
- Case-sensitive everywhere: `finding:` / `MUST-FIX` fail.
- **Paths containing spaces cannot be expressed** (space is the field
  separator). Known limitation, accepted.

### 1.4 What is not a finding (rule E_NO_REPORT)

Any line not starting with the exact prefix `FINDING:` is prose: tolerated,
ignored by the auditor, and **never counted**. Therefore:

- A body with ≥1 `FINDING:` line is a report iff every `FINDING:` line parses
  (§1.3). Prose around it is free.
- A body with **zero** `FINDING:` lines is valid iff it is the exact
  no-findings sentence (§1.2); otherwise **E_NO_REPORT**. Prose-only bodies
  with findings "described in English" die and retry. This is deliberate: a
  weaker model that skips the prefix gets the format re-injected on retry.

### 1.5 Acceptance algorithm (the auditor's whole job for one comment)

```python
def valid(body: str, author: str) -> list[str]:   # [] == counted
    errors = []
    lines = body.split("\n")
    m = TAG_RE.match(lines[0] if lines else "")
    if not m:
        return ["E_TAG"]
    if m.group("profile") != author:
        errors.append("E_AUTHOR")
    if body.strip() == f"[{author}] No findings.":
        return errors                            # E_TAG/E_AUTHOR already checked
    finding_lines = [ln for ln in lines if ln.startswith("FINDING:")]
    if not finding_lines:
        errors.append("E_NO_REPORT")
    for ln in finding_lines:
        fm = FINDING_RE.match(ln)
        if not fm:
            errors.append(f"E_FINDING {ln!r}")
        elif int(fm["start"]) > int(fm["end"]):
            errors.append(f"E_RANGE {ln!r}")
    return errors
```

Only the **latest attempt** per role counts (fan-out card's rule, restated here
so skills do not be surprised). Severities:

- `must-fix` — breaks the card's requirement, correctness, security, or data.
  Blocks approval.
- `should-fix` — real defect, ship is survivable.
- `nit` — style or preference. Never blocks.

---

## 2. Valid examples

One per role. These are copied verbatim into the reference checker's self-test
(`review_format_check.py --self-test`), so they are guaranteed to parse.

### 2.1 `architect-a` — Architect 1, two findings + a preamble line

```
[architect-a] Review of the dispatch retry change, callers-first pass.
FINDING: hermes_cli/kanban_db_dispatch.py#L2147-L2150 _force_load_skill mutates the shared skill registry instead of a per-run copy, so concurrent reviews cross-load skills; violates Single Responsibility — the claim path should ask, not mutate. must-fix
FINDING: hermes_cli/kanban_db_dispatch.py#L2224-L2230 the comment says ready and review loops share one budget but nothing enforces it; extract a named Budget class (Extract Class). should-fix
```

### 2.2 `architect-b` — Architect 2, precedent-first pass

```
[architect-b]
FINDING: plugins/kanban/service.py#L88-L104 this re-implements per-profile lock files; hermes_cli/update_lock.py#L595-L620 already solves profile-scoped locking and is used by two other callers — adopt that precedent (Don't Repeat Yourself) or justify in a comment. should-fix
```

### 2.3 `correctness` — card says one thing, code does another

```
[correctness] Card: "retry 3 times at 3/9/27s". Code:
FINDING: hermes_cli/review_auditor.py#L140-L152 delay factor is 2 (3s, 6s, 12s), card and spec say factor 3 (3s, 9s, 27s); the retry schedule is wrong for every retry. must-fix
```

### 2.4 `test-viewer` — unhandled input + a test that proves nothing

```
[test-viewer]
FINDING: tests/test_review_auditor.py#L201-L218 no test feeds an author/tag mismatch comment; E_AUTHOR has zero coverage and would regress silently. should-fix
FINDING: tests/test_review_auditor.py#L220-L235 test_accept_valid passes the same string on pre- and post-change code (body with no findings predates this change), so it cannot fail on broken code — assert against the old parser's failure too. must-fix
```

### 2.5 No-findings comment (any role; shown for `test-viewer`)

```
[test-viewer] No findings.
```

---

## 3. Invalid examples (each must produce the named error)

| # | author (recorded) | body | error(s) | why |
|---|---|---|---|---|
| 1 | `correctness` | `correctness: found two issues\nFINDING: src/a.py#L1-L2 bad must-fix` | E_TAG | no square brackets on line 1. |
| 2 | `correctness` | `[test-viewer]\nFINDING: src/a.py#L1-L2 bad must-fix` | E_AUTHOR | tag says `test-viewer`, author is `correctness` — signing as another reviewer. |
| 3 | `test-viewer` | `[test-viewer]` | E_NO_REPORT | bare tag: neither findings nor the exact no-findings sentence. |
| 4 | `test-viewer` | `[test-viewer]\nFINDING: src/a.py#L1-L2 bad` | E_FINDING | severity token missing. |
| 5 | `test-viewer` | `[test-viewer]\nFINDING: src/a.py bad, see lines 1-2, must-fix` | E_FINDING | no `#Lstart-Lend` GitHub anchor. |
| 6 | `test-viewer` | `[test-viewer]\nFINDING: src/a.py#L2-L1 inverted range, nit` | E_RANGE | start > end. |
| 7 | `test-viewer` | `[test-viewer]\nFINDING: src/a.py#L5-L5 the cache key ignores the profile name\nso two profiles collide should-fix` | E_FINDING | finding wrapped across two lines: the `FINDING:` line has no trailing severity (the wrapped tail fell into ignored prose), so the line fails the shape check — keep one finding on one line. |
| 8 | `test-viewer` | `[test-viewer] LGTM. No findings.` | E_NO_REPORT | no-findings body must be the exact sentence; extra prose makes it a body with zero findings that is not the exact sentence. |
| 9 | `test-viewer` | `[test-viewer]\nFINDING: src/a.py#L1-L2 wrong MUST-FIX` | E_FINDING | severity is case-sensitive, lowercase only. |
| 10 | `test-viewer` | `[test-viewer]\nFINDING: /abs/src/a.py#L1-L2 path from repo root required nit` | E_FINDING | leading `/` — path must be repo-root-relative. |

---

## 4. Decisions taken in this spec (downstream cards: do not re-decide)

- **D1 — literal `FINDING: ` line prefix.** Makes findings unambiguous against
  prose, keeps the auditor's regex trivial, and a skipped prefix produces a
  deterministic death+retry instead of silent misparse. Prose is tolerated.
- **D2 — severity is the last token, bare word.** Matches the parent card's
  field order (location, comment, severity). Bracketed severities would collide
  with the name tag; `severity=key=value` would add noise. Cost: comment prose
  must not end on a severity word (documented §1.3).
- **D3 — always a full `#Lstart-Lend` range**, single-line findings written
  `#L42-L42`. Uniform shape beats a two-case regex; GitHub accepts the
  degenerate range.
- **D4 — exact no-findings sentence, nothing else.** `No findings.` verbatim
  per Evan's words ("says exactly `No findings.`"); any trailing prose kills
  the comment. Want to explain? File it as a nit.
- **D5 — tag charset = Hermes' own `_VALID_PROFILE_RE`**, and tag must equal
  the recorded `author` column. Two independent anti-forgery layers per the
  fan-out card.
- **D6 — one finding per line; continuations invalid.** Wrapping would either
  silently drop into prose or need a second continuation rule; 500 chars of
  single-line comment is enough to state a finding.
- **D7 — no paths with spaces.** Space is the field separator; accepting
  quoted paths doubles parser complexity for a case this fleet does not have.
- **D8 — auditor enforces shape, not truth.** Path existence and correct line
  numbers are reviewer duties (skills); the auditor only runs the regexes
  above on the comment body plus `start <= end`. The auditor never checks out
  the repo and never edits or deletes comments.

## 5. Plain-English notes (fleet plain-English rule)

- **Auditor** — the plain-Python program the fan-out card builds; it decides
  whether each reviewer comment counts, using only the regexes in §1.
- **`task_comments` table** — the SQLite table behind kanban comments; its
  `author` column is what the `[tag]` must match, because the writer cannot
  choose it freely.
- **Review lane / fan-out card** — the board column where finished cards wait
  for review, and card t_1f2a243c ("Reviewer fan-out and review auditor") that
  builds the launcher + auditor which this format feeds.
- **Death** — auditor-speak for "this reviewer gave us nothing usable"; the
  auditor retries the reviewer (3, 9, 27 minutes) as if its process had crashed.
