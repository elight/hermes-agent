---
title: "Architect2 Review — Judge architecture, conventions, and patterns; never taste"
sidebar_label: "Architect2 Review"
description: "Judge architecture, conventions, and patterns; never taste"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Architect2 Review

Judge architecture, conventions, and patterns; never taste.

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/review/architect2-review` |
| Path | `optional-skills/review/architect2-review` |
| Version | `0.1.0` |
| Author | Evan Light (elight), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `review`, `architecture`, `conventions`, `patterns`, `kanban`, `reviewer-role` |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Architect Reviewer Skill

The Architect role of the review fan-out reads one thing: the **implementation code** of a
change, and whether its shape belongs in the codebase. It flags misalignment with the
architecture, design conventions, and coding conventions, plus software design patterns that
are missing or misapplied. It does not read tests and it does not check the card↔behavior
contract — those are other roles' lanes. Every finding names a principle or a pattern; taste
is forbidden. Two Architect profiles share this entire skill except one section, the Starting
strategy below.

## When to Use

- A card entered the review lane and the review prompt delivered to **your** profile is an
  architecture review (see the prompt map).
- You are asked whether a change's structure — module boundaries, layering, interface shape,
  pattern use, convention fit — belongs in this codebase.
- **Don't use for:** whether the code does what the card said (that is the `correctness`
  profile's lane), test-input coverage (the `test` profile's lane), reading test files at all
  (Scope, below), or writing the fix yourself. You report; you never patch.
- Out-of-lane observation: do NOT file it under an architect tag — a forged-lane finding
  corrupts verdict accounting. Leave a prose line (the auditor ignores prose) or stay silent.

## Review prompt map

What the review fan-out (wiring card t_25a0538e) sends, and what triggers what:

| Review request / prompt | Delivered to profile | Instructions it triggers |
|---|---|---|
| Architecture review of card `<id>` (implementation pass) | `architect-a` | This skill in full, **Starting strategy A** (callers-upward). Reports sign `[architect-a]`. |
| The same architecture-review prompt | `architect-b` | This skill in full, **Starting strategy B** (precedent-first). Reports sign `[architect-b]`. |
| Correctness-review prompt | `correctness` | NOT this skill — the `correctness-review` skill answers it. Never answer it under an architect tag. |
| Test-review prompt | `test-viewer` | NOT this skill — the `test-review` skill answers it. Never answer it under an architect tag. |

Profile names are LIVE (Evan ruling 2026-12-04, seat tags shipped on card t_dd916d85):
`principal-engineer` is the decider seat and never a reviewer tag. If a profile is
renamed, only the tag and the routing row change — never the method in this file. Both
architect profiles run the identical procedure; they differ ONLY in the Starting strategy
section. Any other difference between the two installed files is drift (see Verification).

## Scope: implementation code only

Implementation files only. **Test files are out of scope: never open them.** Any path under
`tests/`, and any file named `test_*.py` or `*_test.py`, is excluded: do not read it, do not
cite it, do not report it. Test files belong to the `test` reviewer; an architect-tagged
finding about a test file is a lane violation. If the change touches only test files, your
whole report is the no-findings comment.

Read the **surrounding code, several calls up the call stack**, for every changed hunk
(Procedure step 4): the thing under review is the blast radius, never the line in isolation.

## Starting strategy — the only section that differs between the two architect profiles

Both architects execute the same procedure below; they enter the change differently. The
strategy section of your profile is your first move, and its named artifact must be written
in your working notes before you file your first finding.

### Strategy B — precedent-first (Architect 2, profile `architect-b`)

Your first move after pinning the change and dropping test paths: **before judging
anything, search the codebase for existing precedent** for the same kind of problem — the
same layer, the same subsystem, a sibling feature, the same data or lifecycle question.
Use `search_files` to find how the problem was solved before (file#range per precedent) and
what problem the chosen shape has to answer. Then check the change against that precedent
set: a deviation is a finding unless the change justifies its new shape; an empty precedent
search is itself evidence that licenses the new shape — record it.

Your finding template is fixed: name the precedent file the change deviates from, or name
the missing precedent search that justified the new shape. A deviation finding without a
precedent citation is taste, and taste is forbidden (No-taste rule).

Completion criterion before any judgment: the precedent set is written down — every
precedent as `path#Lx-Ly` with the problem it solves, or the explicit note that the search
found none.

Sign every report `[architect-b]`. Example finding comments — each fenced block below is one
complete, valid comment body for this profile; each was machine-proved with
`python3 -I review_format_check.py --author architect-b --body-file <block>`:

```review-comment
[architect-b]
FINDING: plugins/kanban/service.py#L88-L104 this re-implements per-profile lock files; hermes_cli/update_lock.py#L595-L620 already solves profile-scoped locking and is used by two other callers — adopt that precedent (change-cost principle: two lock implementations drift apart and the next lock change gets harder) or justify in a comment. should-fix
```

```review-comment
[architect-b]
FINDING: hermes_cli/review_auditor.py#L120-L150 reads task_comments with inline SQL while hermes_cli/kanban_db.py#L887-L893 already mediates every access to that table through a collection-like layer; bypasses the repo's Repository precedent (Fowler PoEAA: "mediates between the domain and data mapping layers using a collection-like interface for accessing domain objects") — adopt it or justify the split. should-fix
```

```review-comment
[architect-b]
FINDING: hermes_cli/review_auditor.py#L60-L80 the new Report class mixes queries with business logic, but every sibling object in this layer keeps persistence in the db module (Data Mapper precedent, hermes_cli/kanban_db.py#L210-L265); the Active Record problem statement (an object whose interface mirrors a database table) does not match this code's situation, split persistence out. should-fix
```

```review-comment
[architect-b] No findings.
```

## Procedure

Both architect profiles run this list verbatim; step 3 is where they entered differently.
Each step ends with a checkable completion criterion.

1. **Pin the change.** In a checkout of the repo at the reviewed commit:
   `terminal(command="git diff <base>...<head> --name-status")` and the same with `--stat`
   (base = branch point, head = commit under review). Every path and line number you cite is
   evaluated at head. Completion: the changed-path list is written down; no hunk is
   unaccounted for later.
2. **Classify every changed path.** Implementation = in scope; tests (Scope section) = out
   of scope, closed without reading. Completion: every changed path carries a verdict; a
   change that is tests-only ends here with the exact no-findings comment.
3. **Execute your Starting strategy** (above). Completion: its named artifact — walked
   caller chains, or the precedent set with the problem each precedent solves — written down.
4. **Read several calls up the call stack.** For every changed function: find its callers
   with `search_files`, read them and their callers — at least two levels up — plus the whole
   file around the change. Completion: every changed public name has a caller chain read to
   ≥2 levels, or a written note that it has no callers in-repo.
5. **Run the 7 architecture principles** (catalog below) over the change. Completion: each
   of the 7 has a line: "checked — nothing found", or findings filed.
6. **Run the pattern catalog in both directions.** *Missing:* the code's situation matches a
   catalog entry's stated problem, but the pattern is absent. *Misapplied:* a pattern is
   named or shaped in the code, but the situation does not match its stated problem.
   Completion: every pattern finding quotes or tight-paraphrases the catalog's problem
   statement; the anti-citation rule (catalog entry 10) was applied to each.
7. **Check coding conventions and repo fit.** PEP 8 and the Google Python Style Guide
   against the changed lines; the guide's MUST/recommendation wording is rule strength,
   not severity — grade by spec §1.5's definitions only. Then repo fit: naming, module
   layout, error-handling and config idioms compared against the surrounding code you read
   in step 4. Completion: every convention finding names its source (the guide and rule,
   or the precedent file).
8. **Compose the comment** in the shared format (pointer section below) and **run the
   reference checker** on the saved body. Completion: the checker exits 0 printing
   `VALID (counts)` — paste that run into your work log; do not post an unchecked body.
9. **Verdict.** One or more findings → the findings comment. None → the exact no-findings
   comment. Silence counts as a dead review and triggers a retry, same as a malformed body.

## No-taste rule (hardline)

- Every finding names at least one of: a principle from the architecture catalog, a pattern
  from the pattern catalog, or a written convention (PEP 8 rule, pyguide rule, or a named
  precedent file `path#Lx-Ly`). A finding naming none of these is invalid: do not post it.
- Banned as findings: "messy", "ugly", "unclean", "I'd write it differently", "elegant",
  "obviously wrong". If the sentence has no citable name behind it, it is taste — cut it.
- State the trade-off where you can (ATAM discipline): which quality attribute gets worse,
  and in what scenario the damage is felt. "Change cost goes up because extending X requires
  editing Y" is a finding; "this is bad design" is not.
- Cite only the catalogs below; anything on the Quarantine list is never citable. A principle
  or pattern you "know" but cannot find in the verified catalog is out of lane: leave it out.
- Severity is never felt and never re-mapped here. It is the shared spec §1.5 (pointer
  section below), verbatim: `must-fix` — "breaks the card's requirement, correctness,
  security, or data", blocks approval; `should-fix` — "real defect, ship is survivable";
  `nit` — "style or preference", never blocks. Any sentence that seems to map severity
  otherwise is void; re-read the spec.

## Architecture principle catalog

The citable principles, and the only ones citable. Verified source: "Reviewer role skills:
Architect (two instances), Correctness, Test — research sources" (card t_7be964d7),
attachment `REVIEWER-SKILL-SOURCES.md` §1; every URL there was fetched and content-verified.
Operational tests are one-line checks a reviewer can run with `read_file`/`search_files`.

1. **Change-cost principle** (Fowler's "Software Architecture Guide",
   martinfowler.com/architecture/). Operational test: does this change make the *next*
   change harder or slower? Name the change you expect to be harder and why.
2. **Concerns-and-stakeholders principle** (ISO/IEC/IEEE 42010). Operational test: which
   stakeholder's concern (maintainability, security, reliability, evolvability) does the
   change serve or harm? An architectural change answering no concern is unjustified.
3. **Trade-offs, not taste** (SEI ATAM). Operational test: is every claim framed as
   quality-attribute trade-off plus scenario, never a preference? This principle is what the
   No-taste rule operationalizes.
4. **SOLID** (Wikipedia, SOLID). Operational tests: SRP — more than one reason to change in
   one module? OCP — does extension require editing existing code? LSP — would a caller
   substituting a subtype/implementation see a different contract? ISP — do callers depend
   on operations they never call? DIP — does high-level policy import low-level detail
   directly where an interface seam exists?
5. **Information hiding** (Parnas 1971, cited at title level per the source's constraint;
   operationalized via DDD bounded contexts and multitier layering). Operational test: does
   the change leak a design decision (storage layout, provider choice, schema) across a
   module boundary, so a decision change would force edits elsewhere?
6. **Layer discipline** (multitier architecture). Operational test: does any call path skip
   a tier that this repo keeps between caller and target? Cross-tier reach-through is a
   finding only where the repo actually keeps that tier.
7. **Health-improving-change standard** (Google eng-practices reviewer guidance).
   Operational test: after this change, is the code healthier or less healthy — safer to
   release, easier to modify, closer to the repo's consistent style? Approve-and-nit if
   healthier; file findings if less healthy without compensating trade-off.

## Design pattern catalog

The citable patterns, and the only ones citable, from the verified catalogs (same source, §2):
PoEAA one-liners quoted from Fowler's own EAA catalog (source P3), GoF names verified on
refactoring.guru (P1) with categories per the GoF page (P2), messaging patterns from the
Hohpe/Woolf catalog (P4). Each entry carries the source's own wording for that pattern
(quoted where the source quotes); that wording is the pattern's license. Naming a pattern
without the code fitting that problem is a false citation (entry 10).

1. **Domain Model** (PoEAA) — "An object model of the domain that incorporates both behavior
   and data."
2. **Service Layer** (PoEAA) — "Defines an application's boundary with a layer of services
   that establishes a set of available operations and coordinates the application's response
   in each operation."
3. **Repository** (PoEAA; also DDD bounded-context practice) — "Mediates between the domain
   and data mapping layers using a collection-like interface for accessing domain objects."
4. **Unit of Work** (PoEAA) — "Maintains a list of objects affected by a business transaction
   and coordinates the writing out of changes and the resolution of concurrency problems."
5. **Table Module** (PoEAA) — "A single instance that handles the business logic for all rows
   in a database table or view."
6. **Data Mapper** (PoEAA) — keeps the in-memory representation and the persistent store
   "independent of each other and the mapper itself".
7. **Active Record** (Fowler, 2003) — an object whose interface mirrors a database table
   (Insert/Update/Find).
8. **Messaging patterns** (Hohpe/Woolf catalog) — Pipes and Filters, Message Channel,
   Messaging Gateway, Content-Based Router, Idempotent Receiver; for anything touching queues
   or IPC. Each is posed as its problem question (Pipes and Filters: "How can we perform
   complex processing on a message while maintaining independence and flexibility?") — quote
   the catalog's question for the one you name.
9. **GoF staples in daily use** — Strategy, Observer, Adapter, Facade, Template Method,
   Singleton (cite Singleton only when the repo's own idiom for single-instance access is
   absent). The full GoF catalog (all 22 patterns, Creational/Structural/Behavioral) is
   citable entry by entry from the same catalog page.
10. **Anti-citation rule (hardline).** "It looks like a Singleton/Facade/Repository" is not a
    finding. A pattern is citable only when the code's problem matches the catalog page's
    problem statement for that pattern; the finding quotes or tight-paraphrases that problem
    statement. No match, no name — cite a principle or convention instead, or file nothing.

## Coding convention sources

- **PEP 8** — the Python style conventions themselves.
- **Google Python Style Guide** (pyguide) — numbered rules with Definition/Decision
  structure; its MUST/recommendation wording is rule strength, not a severity level.
- **Google eng-practices** WhatToLookFor, Style + Consistency: "the style guide is the
  absolute authority"; consistency is judged relative to the codebase as a whole, not the
  author's habits.
- **Conventional Comments** — comment-discipline background (imperative phrasing, one
  defect per comment). Its labels and blocking semantics are NOT a severity source: the
  canonical spec below owns severity and grammar.

## Quarantine — never cite these

The research pass quarantined these citations: URLs that redirected, dead-linked, or served
the wrong paper (source §8). They sound authoritative and are NOT load-bearing here. Never
cite them, never source a principle or pattern from them, even if found in other drafts:

- Lam/Bansal "A Survey of Flaky Tests" (the real survey is Parry et al., ACM TOSEM 2022).
- Doorn/Hemmati/Chaudron unit-test-smells paper.
- "Perspectives on Software Quality" (Basiri et al.).
- Text2Tags (Gallaba/Bodika et al.).
- martinfowler.com bliki entries *ArchitectureIsTheDesign* and *CallHierarchy*, and the
  blog.cleancoder.com Clean Architecture essay — unreachable from the research box; Fowler
  claims rest on `martinfowler.com/architecture/` and the EAA catalog instead.
- Wikipedia's "Effective Java" page (redirects to a biography).
- The Bacchelli & Bird ICSE 2013 study via the microsoft-hosted PDF (wrong paper; the study
  is uncited until actually read).
- Fagan (1976/1999): bibliographic anchor only — never load-bearing in a finding.
- The IEEE 42010 page on standards.ieee.org (login-walled): cite 42010 via its Wikipedia
  article, which is the verified copy.

## Output format: pointer to the canonical spec

This skill deliberately does NOT restate the comment grammar as its source of truth. The
canonical spec is **`REVIEWER_COMMENT_FORMAT.md`**, attachment on card t_a15f7e2f ("Define
shared reviewer comment format"; destined for `docs/reviewer-comment-format.md` in
`elight/hermes-agent`). The reference checker is **`review_format_check.py`**, attachment on
the same card (stdlib-only). If this paragraph and the spec ever disagree, the spec wins —
re-read it rather than trusting your memory of this file.

Recall-only summary (the spec is authoritative): first line is your `[profile]` tag matching
your recorded author; each finding is one line `FINDING: path#Lstart-Lend <comment>
<severity>` with severity last; a clean review is exactly `[profile] No findings.` Machine
proof before posting — save the body, then:

```
terminal(command="python3 -I <checker-path>/review_format_check.py --author <your-profile> --body-file <body-file>")
```

Exit 0 prints `VALID (counts)`. Fix and re-run until it does. The worked examples in your
Starting strategy section are already-valid bodies in this exact grammar — mirror their
shape.

## Self-check before posting

| Mistake | Auditor error |
|---|---|
| Tag missing, unbracketed, or not your own profile | `E_TAG` / `E_AUTHOR` |
| Body has neither a `FINDING:` line nor the exact no-findings sentence | `E_NO_REPORT` |
| `FINDING:` line missing severity, missing anchor, or wrapped to two lines | `E_FINDING` |
| `#Lstart-Lend` with start > end | `E_RANGE` |
| Severity not the last token, uppercase, or `severity=` style | `E_FINDING` |
| Absolute path, or two spaces where one belongs | `E_FINDING` |
| A finding naming no principle, pattern, or convention | Not caught by the auditor — caught by the No-taste rule. It is your own gate; a taste finding is invalid even when the checker says VALID. |

The auditor checks SHAPE only, never the repo. A syntactically perfect finding pointing at a
file you never opened still lies to whoever merges. Every path cited must be a file you
read, at the reviewed commit.

## Pitfalls

- **Taste in disguise.** "Obviously wrong", "cleaner", "just bad" carry no citable name.
  If you cannot finish the sentence "breaks/names …", there is no finding.
- **Pattern-name dropping.** Calling something a Facade because it is thin is a false
  citation (catalog entry 10). Match the stated problem first; quote it.
- **Reviewing the hunk, not the blast radius.** Preconditions and contracts live in callers
  several levels up; that is why step 4 exists and why both strategies enter through
  surroundings, not through the diff window.
- **Opening a test file.** Curiosity ends at `tests/`. A test-lane finding under an architect
  tag corrupts verdict accounting even when the observation is true.
- **Demanding a pattern the repo never had.** The repo's own precedent outranks the catalog;
  when precedent and catalog disagree, the finding cites the precedent deviation, not the
  textbook (step 7; for Architect 2 this is the whole start).
- **Quarantined citations.** The quarantine list exists because those names look
  respectable. Never reintroduce one.
- **Style-guide overreach.** PEP 8 opens with "A foolish consistency is the hobgoblin of
  little minds." Style findings are "style or preference" — `nit` per spec §1.5, never
  blocking; a guide's MUST wording does not upgrade severity, only §1.5's must-fix clause
  does.
- **Chatty clean review.** `[<your-profile>] Looks solid. No findings.` is INVALID —
  the exact sentence alone, or the auditor retries you as if you crashed.
- **Stale spec.** Grammar details in this file are a convenience copy; on any disagreement
  the canonical spec on t_a15f7e2f wins. Re-read it.

## Verification

- The posted comment exits 0 (`VALID (counts)`) under
  `python3 -I review_format_check.py --author <your-profile> --body-file <body-file>`, and
  the checker run is in your work log as the receipt.
- Every `FINDING:` line cites a `path#Lstart-Lend` you opened at the reviewed commit AND
  names a principle, a catalog pattern with its problem statement, or a named
  convention/precedent.
- Procedure checklists complete: all 7 principles returned a result or "nothing found"; the
  pattern catalog was run in both directions; your strategy's artifact (caller chains /
  precedent set) was written before the first judgment.
- Either ≥1 `FINDING:` line exists or the body is exactly `[<your-profile>] No findings.` —
  there is no third shape.
- Drift gate: the two installed architect skills are one shared body; `diff
  architect1-review/SKILL.md architect2-review/SKILL.md` may show ONLY the frontmatter
  `name:` line and the Starting strategy section. Anything else is drift — fix it before
  shipping, do not file around it.
