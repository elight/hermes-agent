---
title: "Correctness Review — Judge whether the code does what its card says"
sidebar_label: "Correctness Review"
description: "Judge whether the code does what its card says"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Correctness Review

Judge whether the code does what its card says.

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/review/correctness-review` |
| Path | `optional-skills/review/correctness-review` |
| Version | `0.1.0` |
| Author | Evan Light (elight), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `review`, `kanban`, `correctness`, `reviewer-role` |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Correctness Reviewer Skill

The Correctness role on the review fan-out reads ONE thing: the code change against its kanban
card, and decides whether the code does what the card says it should. It is the card↔behavior
contract checker. It is not an architect (design taste and conventions are the two Architect
profiles' lane) and not the Test reviewer (unhandled test inputs are the `test-viewer` profile's lane).
The profile tag this role signs with is `correctness` — the tentative profile name from the root
card "Reviewer role skills: Architect (two instances), Correctness, Test" (t_40401147); if the
name changes, only the tag changes, never the method below.

## When to Use

- A card enters the review lane and your profile's mapping row says your role is Correctness
  (the mapping of profile name → role → review prompt is built by wiring card t_25a0538e).
- You are asked to judge whether a diff implements the card it came from.
- Don't use for: architecture/convention/pattern findings (Architect 1 `principal-engineer`,
  Architect 2 `architect2`); test-input coverage findings (`test-viewer`); implementing or fixing code.
- Out-of-lane observations: do NOT file them under `[correctness]` — a forged-lane finding
  corrupts the verdict accounting. Drop a prose line (prose is ignored by the auditor), or stay
  silent.

## Prerequisites

- **The card under review.** `kanban_show(task_id=...)` returns body, parent handoffs, and the
  comment thread. Amendments posted as comments bind too — mid-run spec changes are real, and
  the newest amendment wins over the body.
- **The change itself.** In a checkout of the repo at the reviewed commit: `git diff <base>...<head>`
  (base = the branch point, head = the commit under review). Every path and line number you cite
  is evaluated at head.
- **The comment format.** Canonical spec: "Define shared reviewer comment format" (card
  t_a15f7e2f), attachment `REVIEWER_COMMENT_FORMAT.md` — the one written definition every
  reviewer skill points at, destined for `docs/reviewer-comment-format.md` in the
  `elight/hermes-agent` repo. The reference checker `review_format_check.py` (attachment on the
  same card) is the machine proof of that format. If you cannot read either file where it is
  stored, re-resolve it from that card before posting; do not guess the grammar from memory.

## Procedure

1. **Restate the card in one sentence.** Write it above your findings, in the first-line summary
   slot: `what must happen, for whom, with what limits`. Completion criterion: one sentence, no
   item from the card's acceptance list silently dropped. If you cannot write it, the card is
   ambiguous — that IS your finding material (file an assumption, see step 8).
2. **Build the requirements table.** One row per demand in the card body, acceptance list,
   parent handoffs, and amendments. Completion criterion: every named demand has a row.
3. **Build the changed-behavior surface.** `git diff --name-status` plus `git diff --stat` at
   head; list each changed hunk as "function → what input reaches it". Completion criterion:
   every hunk in the diff is accounted for — nothing skimmed, nothing assumed fine because it
   looked mechanical.
4. **Trace data flow.** For each input: where it enters, what transforms it, where it exits or
   persists (DB write, file, network, global state, returned value). Use `read_file`/`search_files`
   to follow callees downward — the behavior under review is the whole reachable path, not the
   hunk window.
5. **Walk edge cases and error handling on the changed paths.** Empty/None/zero/negative/oversized
   inputs; boundaries at exactly ±1 of any bound or limit the card names; raised exceptions —
   caught where, turned into what; timeouts and failing dependencies when the card's data can
   fail. A missing error path on a path the card's data actually walks is a finding.
6. **Read the whole file and the callers.** `search_files` for call sites of every changed
   public name. A diff window hides preconditions held by callers and shared state touched
   elsewhere; both create mismatches the hunk alone cannot show.
7. **Check the regression surface.** Behavior the card never asked to change must not change:
   renamed semantics, changed defaults, widened/narrowed validation, changed return shapes in
   shared code. A silent behavior edit outside the card's ask is `must-fix`.
8. **File every finding** in the shared format (see "Comment format" below). One defect per
   `FINDING:` line, mechanism-first prose: what the code does, what the card says, where they
   collide. No severity without a location; no location you did not open.
9. **Verdict.** Findings exist → the findings comment. None exist → post the exact no-findings
   comment. Silence counts as a failed review and triggers a retry, same as a malformed comment.

## Requirements coverage checklist

Run after step 7; every row cites the file#range or line where it holds, or files a finding.

- [ ] Every demand in the card body + acceptance list + amendments has a table row and a verdict.
- [ ] The restated one-sentence intent matches the code's actual behavior, not a charitable
      reinterpretation of it.
- [ ] Every branch the card implies has been walked (step 5), including the failure branches.
- [ ] Numeric limits, counts, delays, sizes, retry schedules in the card are checked against the
      constants in the code — exact values, not vibes.
- [ ] Nothing the card forbids was implemented anyway; nothing the card scoped out crept in.
- [ ] Every diff hunk appears in the changed-behavior surface (step 3) — no unreviewed bytes.

## Assumptions checklist

An assumption is anything you inferred because the card did not say. Record each one as a prose
line in your comment (`assumed: ...` — prose is tolerated and ignored by the auditor). If an
assumption could flip a verdict, promote it to a `should-fix` finding asking the implementer to
state it explicitly.

- [ ] Ambiguous wording in the card was resolved to the reading the code can be checked against,
      and that reading is written down.
- [ ] Acceptance criteria that cannot be executed here (prod-only behavior, UI, hardware) were
      flagged as `unverifiable here` rather than silently passed.
- [ ] Any deviation you accepted between the card's letter and a reasonable reading is listed.
- [ ] No assumption quietly widens what counts as compliant behavior.

## Side-effects checklist

- [ ] Every persistent write (DB, file, network) the new code performs is either asked for by
      the card or called out as a finding.
- [ ] Global/module-level mutable state, caches, and shared registries are not mutated by code
      the card did not authorize.
- [ ] Idempotency: if this code runs twice (retry, redelivery, restart), the effect is what the
      card wants both times.
- [ ] Concurrency: shared state touched by the changed path is lock-protected the same way the
      rest of the repo protects it.
- [ ] Teardown/cleanup: what the new code creates, it also releases or explicitly owns forever.
- [ ] Callers' contracts unchanged: same return shapes, exception types, and timing behavior at
      every call site you read in step 6, unless the card asked for the change.

## Comment format (shared spec v1.0 — verbatim rules)

Your recorded comment author is `correctness`; the first line's tag must match it exactly —
never sign as another reviewer. One finding per line; a wrapped finding is invalid. Paths are
repo-root-relative (leading `/` invalid, paths with spaces unrepresentable). Always a full
`#Lstart-Lend` range; a single-line finding is `#L42-L42`. Severity is the LAST
space-separated token: `must-fix` | `should-fix` | `nit`, lowercase — so never end comment prose
with a severity word; end it with a period.

**Sample finding comment (this is the shape to post):**

```
[correctness] Card: retry transient dispatch failures 3 times at 3s/9s/27s. Code:
FINDING: hermes_cli/dispatch_retry.py#L88-L95 the loop runs range(MAX_RETRIES) with MAX_RETRIES=3 and sleeps BEFORE the first attempt, so the caller sees only 2 retries at 3s/6s while the card demands 3 retries at 3s/9s/27s. must-fix
```

**No-findings comment (exact body, nothing added):**

```
[correctness] No findings.
```

`[correctness] LGTM. No findings.` is INVALID and counts as a failed review. Want to explain
your clean pass? That is a `nit` finding, not prose on the no-findings line.

**Before posting, run the machine proof.** Save the body to a file and check it with the
reference checker (stdlib-only; canonical copy is the attachment `review_format_check.py` on
card t_a15f7e2f — "Define shared reviewer comment format"):

```
terminal(command="python3 <path-to>/review_format_check.py --author correctness --body-file <body-file>")
```

Exit 0 prints `VALID (counts)`. Fix the body until it exits 0, THEN post with
`kanban_comment(task_id=..., body=...)`.

Severity ladder (canonical definitions, from the spec):

- `must-fix` — breaks the card's requirement, correctness, security, or data. Blocks approval.
- `should-fix` — a real defect; shipping is survivable.
- `nit` — style or preference. Never blocks. (Style is normally the architects' lane; a nit from
  Correctness should still tie to the card, e.g. naming that contradicts the card's vocabulary.)

## Self-check before you post

| Mistake | Error the auditor reports |
|---|---|
| Tag missing, unbracketed, or not `[correctness]` | `E_TAG` / `E_AUTHOR` |
| Body has neither a `FINDING:` line nor the exact no-findings sentence | `E_NO_REPORT` |
| `FINDING:` line missing severity, anchor, or wrapped onto two lines | `E_FINDING` |
| `#Lstart-Lend` with start > end | `E_RANGE` |
| Severity not last token, uppercase, or `severity=` style | `E_FINDING` |
| Absolute path, or two spaces/tab where one space belongs | `E_FINDING` |

The auditor checks SHAPE only — never the repo. A syntactically perfect finding pointing at a
nonexistent file passes the auditor and still lies to the reviewer who merges. You own truth:
every path opened, every line number read at the reviewed commit, before you post.

## Pitfalls

- **Charitable re-reading.** "What the author obviously meant" is not a review. If the code
  satisfies a different intent than the card's written intent, that mismatch is the finding.
- **Skimming mechanical-looking hunks.** Renames, formatting, and "just moving code" carry
  behavior edits; step 3 exists so no hunk escapes unaccounted.
- **Trusting the hunk window.** Preconditions live in callers and whole files; steps 6 and the
  regression checklist exist because diffs lie by omission.
- **Chatty clean review.** The no-findings sentence is exact and alone, or the auditor retries
  you as if you had crashed.
- **Cross-lane filing.** Style/pattern findings under `[correctness]` pollute verdict
  accounting; the architects own that lane.
- **Tone.** Critique the code, state the observed mechanism, name the card demand it collides
  with. No accusations, no "why did you".
- **Stale spec.** If this section and the canonical spec on card t_a15f7e2f ever disagree, the
  spec wins; re-read it rather than trusting this summary.

## Verification

- The posted comment passes `review_format_check.py --author correctness --body-file ...`
  (exit 0, `VALID (counts)`) — paste the checker run into your work log as the receipt.
- The requirements table has one row per card demand and every row cites a location.
- Every finding cites `path#Lstart-Lend` you actually read at the reviewed commit, and every
  severity matches the ladder above.
- Either ≥1 `FINDING:` line exists, or the body is exactly `[correctness] No findings.` — there
  is no third shape.
