# Design: SSDI watcher hold fix

## Recommendation

Make the smallest live change inside the existing prompt-based watcher: replace only the
`KNOWN-HOLD BASELINE` and `ACTIONABLE` paragraphs in the prompt for bones cron job
`361af3c42746`. Keep the schedule, enabled state, skill, delivery routes, 36-hour rule, and
daily reminder rules unchanged.

The accompanying patch is an executable reference for the scratch tests. It is **not** a live
checker installation. The live job has `script=null` and `no_agent=false`; the earlier install
receipt also says there is no live destination for the scratch checker. Do not deploy that
checker or flip the job to script-backed mode in this card. If deterministic enforcement
independent of model adherence is required, file a separate design for a script-backed job.

**Design only:** no live cron, state, draft, hold, sent log, mail, or service was changed.

## Current facts and ownership

- The Social Security disability insurance (SSDI) watcher is bones cron job `361af3c42746`.
  Its owner is `/mnt/sdj2/hermes/profiles/bones/cron/jobs.json`; the job is prompt-based
  (`script=null`, `no_agent=false`). The current prompt explicitly says not to suppress pending
  drafts, which is the false-alarm mechanism.
- The reviewed hold identity remains `ssdi_hold`, mtime
  `2026-12-12T21:49:00.724624+00:00`, SHA-256
  `28fdd8d50b69c64c27760903d68e169fe4931b74a2b3faca3158b00e40cfe7b3`.
  Its safe metadata includes `period_end=2026-12-12`; the hold reason is not used or reported.
- The sender already has the desired fail-closed period semantics in
  `/mnt/sdj2/hermes/profiles/bones/scripts/ssdi_monthly.py:487-539`: it validates the draft
  period, canonicalizes ISO dates, and compares the hold and draft dates. The send path checks
  that validation before sending at lines 547-564. The watcher should mirror that rule, not
  invent a second date interpretation.
- At the read-only checkpoint on `vinzclortho` at `2027-01-01T15:25:40Z`, the pending path was
  absent. The live cron, hold, and sent-log hashes were respectively
  `f86887b3618fdfa3995ed780fd0a526bf90fe3afa493eae51e238daec0cced94`,
  `28fdd8d50b69c64c27760903d68e169fe4931b74a2b3faca3158b00e40cfe7b3`, and
  `92b184604255a2a6f4821b1117d1b9475ec8571b3e8c1c404d6e532cf6545b6e`.
  These are checkpoint values, not claims about earlier scheduler metadata.

## Required decision rule

1. **Read without guessing.** An absent draft or hold is different from an unreadable or
   malformed one. Invalid JSON, an invalid draft shape/status, an unreadable file, or a
   non-file at either state path must produce an alert/error, never silence.
2. **Validate a pending draft.** Require valid `period_start` and `period_end` strings,
   canonicalize them as calendar dates with `date.fromisoformat`, and require start not after
   end. A missing or invalid period is `pending_period_invalid`. Sent or absent drafts do not
   need a pending period and do not produce a pending warning.
3. **Identify the hold narrowly.** Only the exact reviewed file/mtime/SHA-256 baseline is the
   known hold. Parse its JSON and require a valid `period_end`. A different hold, a plain-text
   or malformed hold, a missing/invalid hold period, or an unreadable hold is actionable; it is
   never an exemption, even if its date happens to match.
4. **Suppress only an exact match.** For a pending draft older than 36 hours, suppress the
   pending warning only when the exact known hold is valid and its canonical `period_end` equals
   the draft's canonical `period_end`. The known hold itself remains exempt. If the dates differ,
   the pending warning remains. With no hold, the existing pending rule remains.
5. **Fail closed.** A missing period, malformed hold, different hold, or unreadable draft must
   alert. Do not turn a parse/read error into “no hold” or “no draft.”
6. **Preserve the other lanes.** Genuinely actionable warnings keep the existing signature,
   first-warning, same-day `NO_REPLY`, later-day reminder, PM route, and failure route behavior.
   Reports contain only file names, dates, and states. Never copy the hold reason, draft recipient,
   subject, body, medical details, claim details, visit count, or raw calendar data.

## Implementation package

- `t_00969793-ssdi_watch_check.patch` applies to the reviewed round-3
  `ssdi_watch_check.py`. It adds canonical period parsing, safe read/error handling, safe hold
  metadata, and the exact-match suppression in `pending_warning`/`hold_warning`. It leaves the
  reminder and delivery functions unchanged.
- The patch also updates `PROMPT_POLICY` with the same rule. The old contradictory phrase
  “do not suppress pending drafts” is removed. The replacement explicitly says that a different
  hold alerts even when its date matches, and that sent or absent drafts with the exact known
  hold are silent.
- `t_00969793-make_ssdi_hold_prompt_change.py` is a current-prompt scratch generator. It finds
  exactly one old policy block, refuses a missing or already-updated block, changes only the
  target job's `prompt`, and optionally writes a prompt file for the later authorized CLI edit.
  It does not rewrite `jobs.json` by hand and does not change delivery, schedule, or enabled
  fields.
- Update the old test fixtures to the real producer shape: pending fixtures need
  `period_start` and `period_end`. Update safe report-key assertions for the new `period_end`
  and hold `period_valid` metadata. Do not weaken the content-privacy assertions.
- No change is needed in `ssdi_monthly.py`; its sender validation is the reference. No live
  checker destination is invented.

## Five-case acceptance matrix

| Case | Synthetic fixture | Required result | Test |
|---|---|---|---|
| Known hold + matching pending period | Old pending draft, both end dates `2026-12-12`, exact reviewed hold identity | `decision=silent`, `deliver=false`, no actionable warnings | `test_known_hold_matching_pending_period_is_silent` |
| Known hold + different pending period | Same exact hold, old pending draft ends `2026-12-11` | `decision=reminder`, `deliver=true`, pending warning remains | `test_known_hold_different_pending_period_still_reminds` |
| Missing pending `period_end` | Old pending draft without `period_end`, exact known hold | Error envelope, `deliver=true`, safe `pending_period_invalid`; never suppressed | `test_missing_pending_period_end_fails_closed` |
| Different hold | Different hold with the same period as the pending draft | Reminder/alert; the different hold is not exempt | `test_different_hold_does_not_suppress_matching_period` |
| Sent or absent draft + known hold | Valid sent draft without a pending period, and separately no draft file | Both subcases are silent with the exact known hold | `test_sent_and_absent_draft_with_known_hold_are_silent` |

Additional required regression coverage is in the same test file: missing hold `period_end`,
malformed known hold, unreadable draft, daily reminder cadence, exact reviewed hold identity,
and exclusion of synthetic recipient/subject/body/medical/raw markers. Warning objects must have
exactly `file`, `date`, and `state` keys.

The tests use synthetic state and override only the hold identity baseline. A separate assertion
pins the production baseline hash and mtime. They do not read or write live SSDI state, cron, or
mail. The current-live probe is read-only and writes its reminder only inside scratch.

## Verification receipts

The durable files are under `design/receipts/` in this branch.

- Old control: **11 tests, 4 expected failures** (`old-control-red.log`). The failures are the
  matching-hold case and the missing/malformed period cases; this proves the new tests bite.
- Proposed watcher: **11/11 passed** (`candidate-green.log`).
- Current-prompt generator: **3/3 passed** (`prompt-generator-tests.log`), including refusal of
  a missing old block and refusal to apply the new block twice.
- Prior policy suite after the real-period fixture correction: **4/4 passed**
  (`legacy-policy-tests.log`). This covers first reminder, same-day cooldown, later-day reminder,
  missing-folder failure routing, and the existing known/different-hold behavior.
- The patch was dry-run applied and actually applied to a scratch copy of the reviewed round-3
  watcher; `cmp` against the tested candidate was empty. Control SHA-256:
  `e3644699a19f87f0e266b91827b3ebe32ee6e37e099883690a5e13f7d8f6a543`; candidate SHA-256:
  `9680a98c23db08f93cb9c36ae1567a5b5023c8dc0ddd07fbb5218f5be95162da`; patch SHA-256:
  `9e2406a58e5d339dbb3b227242c0f623d8c3c6bd3ef7c94e7d66a4392150cafc`.
- Current-live scratch generation returned `live_unchanged=True; changed_fields=prompt`
  (`current-live-generator.log`). The descriptor records before/after live hash
  `f86887b3618fdfa3995ed780fd0a526bf90fe3afa493eae51e238daec0cced94`, prompt hash before
  `aed89ba0eeb69dc939f97f3b80af65941747126f28263a81c9115f031ec10dd8`, and after
  `1a526e21245989b5eb859580ecc1500fc1e892c31fc3b48de43ccbdd27e9cded`.
- Read-only real-state probe: ordinary return code `0`; policy return code `0`,
  `decision=silent`, `deliver=false`, `actionable=[]` (`live-state-probe.json` and
  `live-state-policy.json`). The pending file was absent and the hold metadata was valid. No
  message was sent and no live reminder file was used.

Example test invocation used for the candidate (the same command shape works with any reviewed
script path):

```bash
WATCH_SCRIPT=/mnt/sdj2/hermes/profiles/code-monkey/cache/scratch/t_00969793-hold-design/candidate/ssdi_watch_check.py \
TMPDIR=/mnt/sdj2/hermes/profiles/code-monkey/cache/scratch \
PYTHONDONTWRITEBYTECODE=1 \
python3 /home/hermes-ops/repos/elight/hermes-agent/.worktrees/t_00969793/design/t_00969793-test_ssdi_watch_hold.py -v
```

## Deployment recommendation — not executed

1. Principal-engineer/PM reviews this design and chooses the normal controlled-change window.
   This run does not authorize or perform that window.
2. In the authorized run, make a dated backup of the live job entry and `jobs.json`. Regenerate
   from the then-current live job with the scratch generator; require `changed_fields=["prompt"]`,
   `live_unchanged=true`, and preserved schedule, enabled state, `deliver`, and
   `failure_deliver`. Do not use the old round-3 generator against the already-updated prompt.
3. Apply only the generated prompt through the profile-scoped CLI route, using the generated
   prompt file. The CLI supports `hermes -p bones cron edit 361af3c42746 --prompt ...`; do not
   pass schedule, delivery, skill, script, or enabled-state options. Do not hand-edit
   `jobs.json`.
4. Read back the job and hashes. Let the next normal scheduled run happen; do not manually fire
   the job or send a test message. Verify redacted metadata only. The current live absent-draft
   case should be silent; matching-pending behavior must be proved in scratch, not by creating a
   live draft.
5. Rollback is to restore the backed-up prior prompt through the same authorized CLI route and
   read back the prior prompt hash and preserved fields. No rollback was needed or performed here.

## Incident report

1. **Problem:** The watcher treats every pending draft older than 36 hours as actionable even
   when the exact intentional hold covers the same period, so it can page about a held draft.
2. **Source:** `/mnt/sdj2/hermes/profiles/bones/cron/jobs.json`, job `361af3c42746`, on
   `vinzclortho`; the old policy is also visible in the reviewed round-3 checker at lines 28-42
   and 133-184.
3. **Impact felt at:** A future PM reminder for this watcher on `vinzclortho`; the reported
   January 1 reminder was a false alarm. The current pending draft was already cleared before
   this design run, so no new live page is claimed.
4. **Measurable impact:** The old scratch control failed 4 of 11 acceptance tests; the proposed
   candidate passed 11 of 11 and the prompt generator passed 3 of 3. The exact time and count of
   real-world false pages are unknown; the January 1 event is reported by the card.
5. **Hosts/services:** `vinzclortho`; bones cron job `361af3c42746`; PM Matrix route
   `matrix:!gTeWa5ICS1u39v72f3JVEcrPzRHzkYyubBm4lu3eN9o`; no port measured.
6. **Time of event:** Reported as the 2027-01-01 reminder; exact event timestamp unknown.
   Verification checkpoint: `2027-01-01T15:25:40Z` on `vinzclortho`.
7. **Blast radius:** Affected future pending drafts handled by this one watcher. Not affected by
   this design run: the already-cleared draft, other watchers/jobs, the sender, live cron/state,
   mail, delivery routes, or any other profile.
8. **Evidence:** The patch, test files, `design/receipts/old-control-red.log`,
   `candidate-green.log`, `prompt-generator-tests.log`, `legacy-policy-tests.log`,
   `current-live-generator.log`, `current-live-prompt-change.json`, `live-state-probe.json`, and
   `live-state-policy.json`; the read-only hash and `hostname`/`date` checkpoint above.
