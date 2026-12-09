---
title: "Forget — Forget a topic across all five stores and prove it in chat"
sidebar_label: "Forget"
description: "Forget a topic across all five stores and prove it in chat"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Forget

Forget a topic across all five stores and prove it in chat.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/note-taking/forget` |
| Version | `0.1.0` |
| Author | Evan Light (elight), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Forget`, `Privacy`, `Deletion`, `Proof`, `Owner-command` |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Forget: on-demand topic purge with a machine-checked proof

Use when the owner says "forget &lt;topic>" (or invokes `/forget <topic>`): run the
`forget_sweep` purge for that topic across the five stores — session store,
lcm-X, Hindsight, clips, wiki pages — and return the proof table to her. This
skill is the on-demand half; the same CLI under cron is the scheduled half, and
promoting clips back is guarded separately by the `curator-check` gate. A
time-range forget ("forget everything from March") is NOT this command — that
mode does not exist yet; refuse it and say so.

The sweep is destructive and irreversible. Her command IS the authorization —
but only when the topic is explicit. Never invent, broaden, or "fix" a topic.

## When to Use

- The owner says "forget &lt;topic>", "/forget &lt;topic>", or "purge &lt;topic>".
- She gives alias terms too ("forget Aurora, alias 'project dawn'") — pass each
  as its own `--alias`.
- Don't use for: time-range forgets (mode unbuilt), dry runs unless she
  explicitly asks for one, forgetting ANOTHER user's data, or when no topic was
  named (ask which topic; execute nothing).

## Prerequisites — config resolution is a closed list

Resolve the sweep config exactly in this order. There is no third way.

1. `$FORGET_SWEEP_CONFIG` (if set): use it, and confirm the file exists.
2. `$HERMES_HOME/forget/sweep.json` (if it exists): use it.
3. Neither → **refuse**. Tell her provisioning is incomplete and point at the
   two paths above. Do not run anything. A sweep with no `--config` refuses at
   the CLI anyway (a 2026-11-29 incident: a config-less demo sweep silently
   defaulted to `$HERMES_HOME` and deleted live sessions) — this skill keeps
   that guard at the command layer so the refusal never depends on remembering.

Never pass `--allow-default-home` (it is the incident, re-enabled) and never
pass `--allow-skip` (a store the config forgot must print NOT CLEAN, not hide).

## How to Run

Run from the hermes-agent install root, with the topic quoted as one argument:

```bash
python -m forget_sweep sweep --topic "<topic>" [--alias "<alias>"]… --config "<resolved config path>" --proof-out "<sweep-home>/forget/proof-<utc-stamp>.json"
```

`<sweep-home>` is the config's `hermes_home` directory — the same directory that
holds `tombstones.jsonl` — not the agent profile's home. Capture the exit code
un-piped. `--dry-run` may be added ONLY when she asked for a preview (nothing is
deleted; the tombstone is not written).

## Procedure

1. Extract the topic exactly as she said it; extract aliases only if she gave
   them. Completion criterion: one quoted topic, zero or more quoted aliases.
2. Resolve the config (closed list above). Refuse if unresolvable.
3. Run the canonical command once. Completion criterion: an exit code in hand.
4. Reply with, in order: the FULL proof table exactly as printed (all five
   rows: `1.session-store`, `2.lcm-x`, `3.hindsight`, `4.clips`,
   `5.wiki-pages`), the snapshot-assertion lines (horizon + oldest-snapshot age,
   primary and replica), the exit-code verdict, and any `unverified` or skipped
   rows named out loud.
5. Interpret honestly:
   - exit 0 → `RESULT: ALL GATES PASSED`; say the topic is gone everywhere the
     proof can check, and gone from every snapshot within ≤14 days.
   - exit 2 → NOT CLEAN (or the no-config refusal). Name every failing/skipped
     row. Never smooth it over, never retry with different flags to get a pass.
6. After a real (non-dry-run) sweep: the tombstone is now live — a forgotten
   topic never re-promotes, because every promotion passes
   `python -m forget_sweep curator-check --candidate <file> --config <cfg>`
   (exit 1 = denied, forever). Say one line that this future-guard is active.

## Pitfalls

- rc=2 doubles as "not clean" and "refused to run" — read the output, not just
  the number. An `ERROR: no --config` refusal means step 2 was skipped; a
  `RESULT: NOT CLEAN` means the sweep ran and something failed.
- The proof table prints `unverified` with a reason when a gate could not prove
  absence. False-negative bias is the product: report it, never upgrade it to
  `gone`.
- Mixed summaries and straddling pages are DELETED, not edited — mention the
  collateral loss the proof table shows (ancestor summaries die with the topic).
- Never quote the forgotten topic into logs, cron output, or nightly reports —
  the proof table goes to HER, in this reply, and nowhere durable.
- One topic per run. Two topics named → two sweeps, two proof tables.

## Verification

The reply is verified by its contents: five numbered rows + snapshot assertion +
verdict, copied from real command output (never re-typed from memory), and the
config path actually used is named. If any of those is missing from your reply,
it is incomplete — re-read the captured output and answer again.
