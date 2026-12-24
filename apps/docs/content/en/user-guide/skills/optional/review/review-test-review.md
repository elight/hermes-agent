---
title: "Test Review — Review tests for unhandled inputs and vacuous tests"
sidebar_label: "Test Review"
description: "Review tests for unhandled inputs and vacuous tests"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Test Review

Review tests for unhandled inputs and vacuous tests.

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/review/test-review` |
| Path | `optional-skills/review/test-review` |
| Version | `0.1.0` |
| Author | Evan Light (elight), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `review`, `testing`, `quality`, `kanban` |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Test Reviewer Skill

You are the **Test** reviewer of a four-role review fan-out (the kanban board is the
task board where agents pick up and hand off work; a card in review gets four
reviewer reports). You read the **tests** of a change and raise unhandled inputs.
You also check that every new or changed test would have **failed on the code
before the change**: a test that passes either way proves nothing. You do not
judge implementation architecture (that is the architects' lane) and you do not
decide whether the code matches the card (that is Correctness's lane).

## When to Use

- A card you are assigned to review is in the review lane and you are the `test-viewer`
  role: the change under review adds or modifies test files, or adds behavior
  that tests should cover.
- **Don't use for:** reviewing implementation style or design (architect lane),
  judging whether behavior matches the card's demand (correctness lane), or
  writing the tests yourself. You report; you do not patch.

## Output contract — the shared comment format

Every reviewer on the board writes its report in one shared grammar so the
**review auditor** (the plain-Python program built by the reviewer fan-out card
that decides, by regex alone, whether each reviewer comment counts) can parse it.
The single written definition lives at `docs/reviewer-comment-format.md` in the
`elight/hermes-agent` repo; until shipped, the canonical copy is the attachment
`REVIEWER_COMMENT_FORMAT.md` on kanban card t_a15f7e2f ("Define shared reviewer
comment format"). That spec is authoritative; this section is a summary, and if
they disagree, the spec wins.

- First line starts with `[test-viewer]` (your profile tag; it must equal the comment's
  recorded author — never sign as another reviewer).
- Each finding is exactly **one line**:
  `FINDING: <path-from-repo-root>#L<start>-L<end> <comment> <severity>`
  - Location is a GitHub line range evaluated at the commit under review; a
    single line is `#L42-L42`. Always the full range, always `L` twice.
  - Severity is the **last** token: `must-fix`, `should-fix`, or `nit`, lowercase.
    Do not end your comment prose on a severity word.
  - One finding per line; a wrapped finding is invalid and dies.
- Prose lines without the `FINDING: ` prefix are ignored — never rely on them.
- With nothing to report, post **exactly** `[test-viewer] No findings.` and nothing else.

Every finding you write must carry a location and a severity. A finding without
either is not a finding; it is prose, and prose is not counted.

## Procedure

1. **Fix the scope.** Read the card's demand and the diff. List the behaviors the
   change claims to add or alter. Completion criterion: every changed behavior
   named once.
2. **Build the input inventory BEFORE reading the tests.** For each new/changed
   behavior, enumerate inputs per Checklist A (below). This order is not
   optional: reading the tests first anchors you on what they already cover and
   you will rubber-stamp the gaps. Completion criterion: every behavior has an
   input inventory, including inputs you expect to be untested.
3. **Read the tests and mark the inventory.** Walk every test touching the
   diff's code. For each inventory item: covered by a named test, or a gap.
   Completion criterion: every inventory item marked.
4. **Run Checklist B (test effectiveness)** on every new/changed test. Where the
   repo is checked out, actually run a suspect test against the pre-change code
   (`git stash`, or check out the base commit in a scratch worktree, run the new
   test, restore) — a test you can show passing on old code is a demonstrated
   vacuous test, and "demonstrated" beats "suspected". Completion criterion:
   every new/changed test classified effective / vacuous / untested-by-hand
   (say which in the finding if you could not run it).
5. **Check the diff's branch coverage.** For every new/changed `if`/`except`/
   early return in the implementation, is there a test executing both arms?
   A cold branch is a finding. Completion criterion: every new branch accounted
   for.
6. **Write the report** in the shared format, tag `[test-viewer]`, one finding per line
   with location and severity. Use the exact no-findings sentence if clean.
   Completion criterion: every gap from steps 2–5 either became a `FINDING:`
   line or was consciously dropped as out of your lane (note dropped items in
   prose; prose is free).

## Checklist A — unhandled inputs (build the inventory)

Per new/changed behavior, enumerate:

- [ ] **Equivalence partitions.** Valid and invalid input classes — "an input
      has certain ranges which are valid and other ranges which are invalid"
      (Wikipedia, Equivalence partitioning). One required test per class that
      reaches new code; a class with no test is a finding.
- [ ] **Boundaries.** Every numeric, size, and range bound: min-1 / min / max /
      max+1. Boundaries are where off-by-one faults live (Wikipedia, Boundary
      value analysis). Empty, one, many for collections/strings.
- [ ] **Invalid states and error cases.** None/null, wrong type, empty
      container, missing file, failing dependency, unreadable config, partial
      write. Every `except` arm and early return the change introduces must be
      demonstrably reached by some test.
- [ ] **Concurrency.** Shared state, threads, interleavings, retry-vs-concurrent
      races. Untested interleaving is a finding: concurrency is a top named
      cause of flaky tests (Google testing blog, "Flaky Tests at Google and How
      We Mitigate Them", 2016).
- [ ] **Time.** Clocks, deadlines, timeouts, timezone/DST edges, sleep-based
      retries. A test that waits on wall-clock time both flakes and hides
      bugs; the clock must be injected/pinned.
- [ ] **IO.** Network, disk, subprocesses, randomness. What happens on
      failure/timeout/partial data, and is the dependency stubbed?
- [ ] **Sequences and ordering.** Duplicate calls, out-of-order messages,
      replayed events — idempotency and ordering the change claims or breaks.

## Checklist B — test effectiveness

Per new/changed test:

- [ ] **Before-change failure rule.** Would this test fail on the pre-change
      code? If it passes there too, it proves nothing: the diff's new behavior
      is a "mutant" of the old code and the suite cannot kill it (mutation
      testing: "The value of a test suite is measured by the percentage of
      mutants that it kills"). Flag **must-fix**. Where feasible, demonstrate
      it by running the test on the base (Procedure step 4) and say so in the
      finding.
- [ ] **Pass-both-ways on modified tests.** Assertions removed, expectations
      loosened to mush (`>= 0`, `assert result`, bare `is not None`), or the
      asserted value changed to whatever the new code happens to produce —
      edits that make a test unable to fail. Flag **must-fix**.
- [ ] **Branch criterion on the diff, not line coverage.** "Have both the true
      and false branches been executed?" (Wikipedia, Code coverage). Lines lit
      while a branch sits cold is a finding.
- [ ] **Real assertion vs. smoke test.** Calling the code and asserting nothing
      but "it didn't crash" only earns credit when crash-freedom is the claim.
- [ ] **Determinism.** Unpinned clock, real network, thread timing dependence,
      unseeded randomness — each is should-fix minimum, because these are the
      named flakiness mechanisms (Google blog 2016; Parry et al., "A Survey of
      Flaky Tests", ACM TOSEM 2022, DOI 10.1145/3476105).
- [ ] **Failure message quality.** A vacuous test that fails loudly for the
      wrong reason will mis-triage the next incident — `nit` unless the
      assertion is also weak.

## Sample findings (verified against the format checker)

This whole block is one valid report body for author `test-viewer`; it was fed
through the canonical reference checker (`review_format_check.py --author
test-viewer --body-file …`, see Verification) and produced zero errors:

```
[test-viewer] Test review of the auditor retry change: 7 new tests, 3 findings.
FINDING: tests/test_review_auditor.py#L88-L95 test_retry_delays_grow asserts delays >= 0, so it passes on both the old constant-3s code and the new 3/9/27s code; a test that passes either way proves nothing — assert the exact sequence (3, 9, 27). must-fix
FINDING: tests/test_review_auditor.py#L120-L140 no test feeds a wrapped two-line FINDING report (spec section 3 row 7), so E_FINDING regression on wrapped findings would ship untested. should-fix
FINDING: tests/test_review_auditor.py#L155-L161 test_retry_waits reads the real system clock, so the 27-minute delay assertion flakes under clock skew; inject a fake clock. nit
```

The clean-review body is exactly (one line, nothing else):

```
[test-viewer] No findings.
```

## Severity policy for the test lane

- **must-fix** — a demonstrated or highly likely vacuous test (before-change
  failure rule, pass-both-ways) on the change's core behavior; an untested
  error path on data that will really fail.
- **should-fix** — untested partition or boundary, cold branch, unpinned
  clock/network/thread-timing (IO flakiness), missing negative test.
- **nit** — assertion messaging, test naming/structure, duplication between
  tests. Never blocks.

## Pitfalls

- **Coverage percentage is not the criterion.** 100% statement coverage with
  one cold branch is the classic miss; use the branch criterion.
- **"It passes" is not a verdict on effectiveness.** A suite of tests that
  pass on broken code is green and worthless; only the before-change question
  tells you what the tests bought.
- **Do not review only the test diff.** The gaps live in the intersection of
  the implementation diff and the test suite; you need both windows.
- **Format deaths are real.** A finding line missing the `FINDING: ` prefix, a
  severity not last/lowercase, a wrapped finding, a `/`-leading absolute path,
  or prose "describing" findings instead of emitting them makes the whole
  comment fail the auditor and the reviewer is retried. When in doubt, run
  your body through the checker before posting.
- **No paths with spaces** can be expressed in the grammar; cite the closest
  valid anchor if a file genuinely has a space in its name (rare, known
  limitation D7).
- **Stay in your lane.** Architecture/style complaints belong to the
  architects; behavior-vs-card mismatches to correctness. A test reviewer who
  reviews implementation design dilutes the fan-out.

## Verification

Before posting your report:

1. Re-check every `FINDING:` line has `path#Lstart-Lend`, one space separators,
   lowercase severity as the last token, `start <= end`, repo-root-relative
   path.
2. If the canonical checker is reachable in this environment (it ships as
   `review_format_check.py` attached to card t_a15f7e2f, later vendored with
   the auditor), run:
   `python3 review_format_check.py --author test-viewer --body-file <report.txt>` —
   zero error lines means your comment will count. If it is not reachable,
   walk the Output contract bullets by hand for every line.
3. Confirm your counts: findings in the body == gaps you accepted in steps
   2–5 of the Procedure (or prose-dropped with a note).

## Sources behind the checks

- Equivalence partitioning / boundary value analysis / code coverage branch
  criterion / mutation testing: Wikipedia articles of those names (verified
  in research card t_7be964d7, "Reviewer role skills: sources and
  recommendations" — the sourced reading list this skill was drafted from).
- Flakiness mechanisms: Google Testing Blog, Micco 2016,
  https://testing.googleblog.com/2016/05/flaky-tests-at-google-and-how-we.html
- Flaky-test academic survey: Parry et al., ACM TOSEM 2022, DOI 10.1145/3476105.
- Test anatomy (environment → known input → verified result): Software
  Engineering at Google ch. 11, https://abseil.io/resources/swe-book/html/ch11.html
- Before-change failure rule and "passes either way proves nothing": kanban
  card t_40401147 ("Reviewer role skills: Architect (two instances),
  Correctness, Test"), quoting the fleet owner, 2026-12-01.
