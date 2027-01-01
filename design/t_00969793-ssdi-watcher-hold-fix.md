# Design: SSDI watcher hold fix

## Recommendation — gate-backed, not prompt-only

Supersedes the prompt-only recommendation in commit `1fa63e22e8101c83b2710844ece0d631c11b99ac`.

Install a read-only pre-run wake gate as `ssdi_watch_gate.py` in the bones profile's
`scripts/` directory, and wire the existing job to it with `script="ssdi_watch_gate.py"`.
Keep `no_agent=false`. Also replace CHECK step 2 and the known-hold/actionable paragraphs
in the job prompt with the explicit period-validation text in the scratch generator.

This is the smallest change that puts the rule on the real cron execution path without
replacing the existing agent, reminder, or delivery machinery:

- The gate runs before the agent on every fire.
- Only the exact reviewed hold, with valid matching period metadata and an old pending
  draft, returns `{"wakeAgent":false}`. Hermes then skips the agent and delivery.
- Every other state returns `wakeAgent=true`, with safe metadata or a fixed error code.
  The existing agent then applies the unchanged daily reminder and delivery rules.
- The gate never writes the reminder file, sends mail, or changes cron/state.

The current live job is prompt-based (`script=null`, `no_agent=false`). The proposed
scratch job changes exactly `prompt` and `script`; schedule, enabled/state, skills,
`deliver`, and `failure_deliver` are preserved. No live change is authorized or made by
this design run.

**Design only:** no live cron, state, draft, hold, sent log, reminder, mail, or service
was changed.

## Current facts and execution path

- The SSDI watcher is bones cron job `361af3c42746`, owned by
  `/mnt/sdj2/hermes/profiles/bones/cron/jobs.json` on `vinzclortho`.
- The reviewed hold identity is file `ssdi_hold`, mtime
  `2026-12-12T21:49:00.724624+00:00`, SHA-256
  `28fdd8d50b69c64c27760903d68e169fe4931b74a2b3faca3158b00e40cfe7b3`.
  Its valid `period_end` is `2026-12-12`; its reason is never read into a report.
- The sender's reference validation is in
  `/mnt/sdj2/hermes/profiles/bones/scripts/ssdi_monthly.py:487-539`: both pending period
  fields are required, ISO dates are canonicalized, start must not follow end, and the
  hold comparison uses the canonical end date. The gate mirrors that rule.
- Hermes' real pre-agent path is `cron/scheduler.py:2329-2355`, which runs the job script
  and honors its wake gate. `cron/scheduler_prompt.py:21-35` recognizes only a final JSON
  object with `wakeAgent` exactly `false` as the silent signal. The gate uses that contract;
  it does not rely on a model to notice a date comparison.
- The gate's default state root is the absolute `state` directory beside its owning
  profile's `scripts/` directory. Deployment must verify that this resolves to
  `/mnt/sdj2/hermes/profiles/bones/state`; a different resolved root is a deployment
  refusal, not a fallback.

## Gate decision contract

The gate reads only the state metadata needed for the decision. It distinguishes an absent
file from an unreadable or malformed file and emits no letter, recipient, subject, body,
medical, claim, hold-reason, or raw-calendar content.

1. Require an existing state directory. A missing/unreadable directory, draft, hold, sent
   log, or reminder file produces a wake-with-error result, never silence.
2. For a present pending draft, require string `period_start` and `period_end`, parse both
   with `date.fromisoformat`, canonicalize them, and require start <= end. A missing or
   invalid period returns `pending_period_invalid` with `wakeAgent=true`.
3. For a present hold, require readable JSON object metadata and a valid `period_end`.
   Malformed JSON, a non-object, a missing/invalid period, or an unreadable hold returns a
   wake-with-error result. A different hold returns `reason="hold"` and wakes even when its
   date matches the draft.
4. Recognize the exemption only when file name, mtime, and SHA-256 all match the reviewed
   baseline. For an old pending draft (strictly greater than 36 hours), return
   `{"wakeAgent":false}` only when the exact known hold and draft have equal canonical
   `period_end` values.
5. A sent or absent draft with that exact valid known hold also returns
   `{"wakeAgent":false}`. The gate first checks sent-log and reminder readability so it
   cannot hide an existing auxiliary-state error.
6. With no hold, an old pending draft returns `reason="pending"` and wakes. A young draft
   returns `reason="none"`; an unknown age returns `reason="pending_unknown_age"`. These
   wake cases retain the existing agent policy.
7. Unexpected gate failures return `wakeAgent=true` with `error="gate_error"`. The gate
   never converts a read/parse/validation error into `wakeAgent=false`.

The last stdout line is compact JSON suitable for Hermes' wake-gate parser. Wake results
contain only fixed error codes, states, canonical dates, and exact-known-hold metadata.

## Prompt and job implementation package

- `t_00969793-ssdi_watch_gate.py` is the production-reference gate. It is read-only and
  uses only the Python standard library.
- `t_00969793-make_ssdi_hold_prompt_change.py` is a scratch generator. It requires the
  current old CHECK step 2 and old policy block, replaces both, sets only
  `script="ssdi_watch_gate.py"`, and refuses any other target-field change or a
  `no_agent=true` target. It writes only beneath this worktree and re-hashes the live
  `jobs.json` before and after to prove it was not edited.
- The new CHECK step 2 explicitly names both `period_start` and `period_end`, requires
  start <= end, requires the hold's `period_end`, limits reports to safe metadata, and
  says that errors/different holds must alert. The new policy block says that only the
  exact known hold with an equal canonical end date suppresses an old pending draft.
- `t_00969793-test_ssdi_watch_gate.py` covers the gate decision matrix and safe output.
- `test_ssdi_cron_path_t_00969793.py` feeds real gate decisions into Hermes'
  `_prepare_job_prompt`/`_build_job_prompt` path. Only the subprocess runner is replaced
  to inject synthetic gate JSON; the scheduler's real wake-gate and prompt assembly run.
- `t_00969793-test_ssdi_watch_hold.py` retains the 11 legacy policy/reminder/privacy
  checks. `t_00969793-test_ssdi_hold_prompt.py` checks generator preservation and refusal
  behavior.
- The earlier `t_00969793-ssdi_watch_check.patch` and its candidate/control files are
  historical scratch controls only. They are not the recommended live installation and
  must not be deployed as a substitute for the gate plus job wiring above.

## Required five-case acceptance matrix

| Case | Synthetic fixture | Required gate/result | Test |
|---|---|---|---|
| Known hold + matching pending period | Old pending draft and exact known hold both end `2026-12-12` | `wakeAgent=false`; real scheduler silent branch; no delivery | `test_known_hold_matching_pending_period_skips_agent`, `test_matching_known_hold_takes_real_scheduler_silent_branch` |
| Known hold + different pending period | Same exact hold, pending ends `2026-12-11` | `wakeAgent=true`, `reason="pending"`; existing reminder path remains | `test_known_hold_different_pending_period_wakes_agent`, `test_different_period_and_missing_period_do_not_take_silent_branch` |
| Missing pending `period_end` | Old pending draft without the field | `wakeAgent=true`, `error="pending_period_invalid"`; prompt still says `must alert` | `test_missing_pending_period_end_wakes_with_error`, scheduler missing-period leg |
| Different hold | Different hold with the same period as the pending draft | `wakeAgent=true`, `reason="hold"`; no exemption | `test_different_hold_wakes_agent_even_with_matching_period`, `test_different_hold_does_not_take_real_scheduler_silent_branch` |
| Sent or absent draft + known hold | Valid sent draft without a pending period, and separately no draft file | `wakeAgent=false`; real scheduler silent branch | `test_sent_and_absent_draft_with_known_hold_skip_agent`, `test_sent_and_absent_known_hold_take_real_scheduler_silent_branch` |

Additional gate coverage includes no hold with an old pending draft, malformed hold,
unreadable draft, and exclusion of synthetic recipient/subject/body/medical markers.
The legacy suite separately covers first reminder, same-day `NO_REPLY`, later-day reminder,
missing-folder failure routing, and content privacy.

## Verification and read-only evidence

The durable receipts are under `design/receipts/`; `design/receipts/README.md` identifies the
canonical final logs and marks the earlier prompt-only artifacts as superseded controls. The
scratch generated job and descriptor are under `design/scratch/`. Final verification checkpoint:
`2027-01-01T15:48:59Z` on `vinzclortho`; gate SHA-256
`afa84143a129361e3412ccdbc81abb1a2bf4da29b523ffd5d884fa25be50e631`.

- `ruff check design` passes with the pinned Ruff 0.15.22; the two former B010 findings are
  removed by direct assignment in the test harness.
- Gate acceptance: 7 tests passed. Legacy watcher policy/privacy: 11 tests passed.
  Prompt generator: 3 tests passed. Scheduler-path acceptance: 4 tests passed.
  Legacy reminder/delivery policy: 4 tests passed.
- The new gate tests were run against the old scratch checker before implementation and
  failed because that checker had no gate API; the old checker is not evidence of a live fix.
- The scratch generator was run against the real `jobs.json` read-only. Its descriptor
  records `changed_fields=["prompt","script"]`, `gate_script_wired=true`,
  `period_check_wired=true`, `no_agent=false`, and preserved delivery/schedule/enabled
  fields. Live SHA-256 before and after was
  `f86887b3618fdfa3995ed780fd0a526bf90fe3afa493eae51e238daec0cced94`.
- A read-only invocation of the gate against the live state with the pending path absent
  returned `{"wakeAgent":false}` and exit code 0. The live `jobs.json` hash was unchanged.
  This is an absent-draft check, not a claim that a live matching pending draft was created.
- No live cron, state, draft, hold, sent log, reminder, or mail was changed and no job was
  manually fired.

## Deployment recommendation — not executed

1. PM/principal-engineer reviews this design and authorizes a controlled change window.
   Back up the target job entry, its prompt, and `jobs.json` through the approved
   profile-scoped route. Do not use this run as deployment authorization.
2. Install the reviewed gate bytes at
   `/mnt/sdj2/hermes/profiles/bones/scripts/ssdi_watch_gate.py` through that approved
   route. Verify its SHA-256 against the reviewed artifact and verify that its resolved
   default state root is exactly `/mnt/sdj2/hermes/profiles/bones/state`. Do not use sudo
   or edit a system path.
3. Regenerate from the then-current live job and require the descriptor to show only
   `prompt` and `script` changes, `no_agent=false`, and preserved delivery/schedule/enabled
   fields. Pass the generated prompt contents through the profile-scoped CLI; do not hand
   edit `jobs.json`. The supported edit shape is:

   ```bash
   hermes -p bones cron edit 361af3c42746 \
     --script ssdi_watch_gate.py \
     --prompt "$(cat /authorized/path/generated-prompt.txt)"
   ```

   Do not pass `--no-agent`, schedule, delivery, skill, or enabled-state options.
4. Read back the job and script hash. Confirm `script="ssdi_watch_gate.py"`,
   `no_agent=false`, the new CHECK step 2, and unchanged delivery/schedule fields. Let the
   next normal scheduled run happen; do not manually fire it or send a test message.
   Verify only redacted metadata and the gate's wake result.
5. Rollback is to restore the backed-up prior prompt and clear the added script through the
   same authorized CLI route, then read back the prior prompt hash and preserved fields:

   ```bash
   hermes -p bones cron edit 361af3c42746 \
     --script "" \
     --prompt "$(cat /authorized/path/prior-prompt.txt)"
   ```

   Remove the installed gate file only through the approved file-deployment route after the
   job no longer references it. No rollback was needed or performed here.

## Incident report

1. **Problem:** The old prompt told the watcher not to suppress pending drafts and did not
   require period reads. A prompt-only patch therefore left the false-alarm mechanism on
   the live path; the old test harness also had two pinned Ruff B010 errors.
2. **Source:** `vinzclortho`, `/mnt/sdj2/hermes/profiles/bones/cron/jobs.json`, job
   `361af3c42746`; design files under `design/` in this worktree.
3. **Impact felt at:** Future PM reminders for held pending drafts and final-head lint;
   this design-only run caused no live service impact.
4. **Measurable impact:** Review round 2 measured two Ruff errors (rc=1) and a generator
   that changed only `prompt`. The revised gate/generator checks are recorded in the
   receipts; the live job hash remained `f86887…c94` during the scratch generation.
5. **Hosts/services:** `vinzclortho`; bones cron job `361af3c42746`; existing PM delivery
   routes; no port measured.
6. **Time of event:** Review feedback was recorded on 2027-01-01 at 10:34 EST. Exact
   verification timestamps are in the receipt logs.
7. **Blast radius:** Future pending drafts handled by this one watcher if deployed. This
   run did not affect the cleared draft, live cron/state/mail, other jobs, the sender, or
   other profiles.
8. **Evidence:** `design/t_00969793-ssdi_watch_gate.py`, the generator and test files,
   `design/scratch/descriptor.json`, and `design/receipts/`; the read-only live probe and
   hash readbacks are recorded there.
