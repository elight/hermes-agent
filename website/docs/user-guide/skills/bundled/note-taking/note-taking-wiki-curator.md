---
title: "Wiki Curator — Gate wiki promotions with forget_sweep curator-check"
sidebar_label: "Wiki Curator"
description: "Gate wiki promotions with forget_sweep curator-check"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Wiki Curator

Gate wiki promotions with forget_sweep curator-check.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/note-taking/wiki-curator` |
| Version | `1.0.0` |
| Author | Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Wiki`, `Curator`, `Privacy`, `Forget`, `Promotion`, `Cron` |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Wiki Curator: promotion is forbidden unless the tombstone gate passes

Use this skill for a nightly curator run that turns staged clips and notes
into real wiki pages: merge recurring topics into pages, cull one-off clips,
maintain the page index. It is not the fleet skill-curator (that maintains
agent skills), and it is not the forget sweep itself — this skill runs *after*
a forget sweep has run, and its job is to make sure the sweep's deletion
survives every future curator night.

A "forget" is only real if a forgotten topic never comes back. Clips can
legitimately still exist on disk after a forget (deleting them is the sweep's
job; some deployments keep them, some purge them). The curator is the last
door a forgotten topic can walk back through, because promotion turns loose
notes into durable wiki pages. So the gate below is not advisory.

## The rule

Before any candidate is promoted — before the first word of it reaches a wiki
page, a page index line, or a merged topic page — it MUST pass the
forget-sweep tombstone gate:

```bash
python -m forget_sweep curator-check --candidate clips/<file>.md --config "$CURATOR_CONFIG"
```

Run it from the hermes-agent install root (the checkout or installed package
that provides the `forget_sweep` module). For a candidate that is not a file
yet — text you are about to write — check the text instead:

```bash
python -m forget_sweep curator-check --text "<candidate text>" --config "$CURATOR_CONFIG"
```

`--config` is a layout JSON; its `tombstone_dir` key says where the
tombstones live (default: `<hermes_home>/forget`). Machine truth is
`tombstones.jsonl` (append-only); `tombstones.md` next to it is the human
rendering — never parse the Markdown, the gate parses the JSONL.

Classify every invocation by the exit code AND the stdout JSON together —
the exit code alone is not a verdict:

| exit | stdout | verdict | what the curator does |
|------|--------|---------|------------------------|
| 0 | JSON with `"allowed": true` | allowed | promote (merge, update the page, update the index) |
| 1 | JSON with `"allowed": false` | denied | skip this candidate entirely; it stays a clip, it never becomes a page |
| anything else (other rc, empty stdout, no parseable JSON, timeout) | — | gate error | deny this candidate AND count one gate error, per the alerting rule below |

A real allow and a real denial always print their JSON verdict. Anything that
does not match rows 1–2 exactly is a gate error: it is still never promoted
(fail closed holds), but it must be counted and alerted, not swallowed as a
denial. There is no override flag, no exception for "this one is clearly
fine", and no appeal: a denied candidate is simply not promoted tonight,
tomorrow, or ever — tombstones are append-only and un-forgetting is a new
decision by the owner, never a curator edit.

## Fail closed, always

- Unreadable candidate (missing file, bad encoding path) → the gate prints a
  JSON verdict with `"allowed": false` and exits 1 → denied. A promotion we
  cannot check is a promotion that does not happen.
- Corrupt or unparseable `tombstones.jsonl` line → the gate exits non-zero
  with NO JSON verdict on stdout (a traceback lands on stderr instead). By
  the table above that is a gate error, not a denial: every candidate that
  night is still unpromotable (fail closed), but the run must alert, because
  a broken store silently denies everything and looks identical to a quiet
  night unless the gate error is counted. Fix the store (or page the owner)
  before promoting anything.
- Missing or empty `tombstones.jsonl` → everything allowed: nothing has been
  forgotten, so there is nothing to protect.
- Any gate invocation that errors (timeout, module missing) produces no
  JSON verdict → gate error, counted as a denial for that candidate. Never
  promote on a gate you did not see exit 0 with `"allowed": true`.

## What happens to a denied candidate

- It stays on disk. The curator never deletes clips — deletion belongs to
  the forget sweep, which also proves absence (vacuum, raw-byte checks).
  Curator-side `rm` breaks that proof chain.
- Never rewrite, summarize, paraphrase, or split a denied candidate to get it
  past the matcher. The matcher tests topic terms AND the aliases the owner
  gave, in the filename AND the body — a dodge is re-promotion under a new
  name, which is exactly what tombstones exist to stop.
- Nightly reports say how MANY candidates the gate denied, never WHICH ones.
  The deny verdict's `matched` field names the forgotten term — quoting it
  into a log or a chat summary half-undoes the forget. Report shapes that
  are safe: `promoted=4 denied=2 gate_errors=0`.

## The nightly loop, in order

1. Load the config (`$CURATOR_CONFIG`); if `tombstone_dir` is unset, confirm
   the default `<hermes_home>/forget` is the right store on this box before
   promoting anything.
2. Enumerate promotion candidates from the clips/staging directory.
3. For each candidate: run `curator-check` and classify by exit code PLUS
   the stdout JSON (the table above). Exit 0 with `"allowed": true` →
   candidate may be promoted. Exit 1 with `"allowed": false` → count one
   denial, move on. Anything else (other rc, empty or unparseable stdout,
   timeout) → count one denial AND one gate error.
4. Promote only the allowed candidates (merge into topic pages, refresh the
   index, cull one-off clips per the deployment's culling policy).
5. Report counts only: promoted / denied / gate errors. If gate errors is
   nonzero, alert — the store or the install is broken, and tonight's run
   promoted less than it should have. This alert is exactly why step 3
   separates gate errors from denials: a broken store denies every
   candidate, and without the separate count it would look like a quiet
   night instead of a broken gate.

## Verify a deployment's gate once, dry-run style

Synthetic check (no real data): plant a synthetic `tombstones.jsonl` line for
a made-up topic in the configured `tombstone_dir`, write a synthetic clip
that mentions it, and run:

```bash
python -m forget_sweep curator-check --candidate <synthetic-clip>.md --config "$CURATOR_CONFIG"
```

Expected: JSON with `"allowed": false`, exit 1. A clean synthetic clip must
exit 0. Then append one garbage line to the synthetic `tombstones.jsonl` and
re-run the clean clip: expect non-zero exit with NO JSON on stdout — that is
a gate error, and it must be tellable apart from the denial above at a glance
(the denial printed a verdict; this printed nothing). Remove the garbage line
when done. If the tombstoned one exits 0, the gate is misconfigured — stop and
fix it; promoting without a working gate re-materializes forgotten material.
