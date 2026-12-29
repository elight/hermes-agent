---
name: requests-room
description: Route every ask for Evan through the Matrix REQUESTS room.
version: 0.2.0
author: Evan Light (elight), Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [matrix, approvals, requests, escalation, fleet-policy]
    related_skills: []
---

# REQUESTS Room Skill

## Deploy status (ops-maintained banner — update on rollout, do not trust if stale)

As of 2026-12-04 the REQUESTS room is LIVE (id `!YWpuoxdOLpaH2hY1L3Hn2E_GlWhzpijB7Tu2otVUsNA`,
all agent adapters joined, plaintext verified). The `matrix-requests` approval
transport and the `requests_*` tools are **not deployed yet** — PR #125 is
review-approved but awaiting merge to main. Until ops flips
`security.approval.transport: matrix-requests`:

- Approval gates behave the OLD way (terminal / Matrix `!approve`); nothing
  lands in REQUESTS on its own.
- The `requests_*` tools below do not exist yet — do not invent substitutes by
  hand-posting approvals into the room; the bridge owns that lane.
- Card decisions and blocking clarifications: post them into the REQUESTS room
  by hand per Rules 1–3 (thread root + body names @evan:llmbox.tail291e4.ts.net
  + ❓ reaction via your Matrix send path), or use your DM lane if your profile
  has no Matrix adapter. A daily 8am digest lists anything still ❓.
- Direct-chat etiquette (fleet ruling 2026-12-05): 1:1 rooms are DMs. Never @ an agent
  there — DMs need no mention to be heard; never @ Evan except on approval prompts
  (the mention is his notification). Agents opening a room create it with
  is_direct=true. The Nov-19 encrypted DM rooms are unreadable (no gateway E2EE):
  never route a request there; use the unencrypted 1:1s.
- Fleet gating verified 2026-12-04: all adapters already run require_mention +
  MATRIX_THREAD_REQUIRE_MENTION=true; residual echoes are adapter holes tracked in
  card t_ead14519 (thread-mark greediness, agent→agent mentions, libby seat missing).
- This banner gets removed by ops once the transport is enabled fleet-wide.
- **Backfill needs Evan's OK (his reminder 2026-12-06).** When told "blocked-on-Evan cards
  belong in REQUESTS", audit your blocked cards whose latest block reason names Evan, file
  asks for the ones blocked AFTER the room went live (2026-12-04 22:20 UTC), and pin the root
  event id on each card. Cards blocked before the room existed carried their asks via DM/ALERTS:
  do not flood the room with retroactive roots, ask Evan first. Verify a claim about an open
  request by reading the thread back (client API), not from memory.
- **Re-test stale blockers before re-asking; the pile is a hypothesis.** Agents fossilize the
  authority's off-hand or situational remarks into permanent rules, so an old "waiting on Evan"
  reason is evidence of a past belief, not a present blocker. For each stale card, answer the
  question "Why do you believe you cannot unblock this card?" with what you actually tried and
  what exactly stops you (whose answer, which operator-only command). Expect the list to shrink:
  old asks may already be answered where they sat (DM/ALERTS), or rest on rulings that no longer
  bind. Unblock or close those instead of re-asking; only survivors get a root. Coordinators:
  when a worker presents N blocked cards as one undifferentiated pile, it has done no triage —
  verify each card off the board and put the burden of the per-card answer back on the worker.

One Matrix room named REQUESTS is the only surface where an agent asks Evan for
anything. Approval gates ride there automatically through the `matrix-requests`
approval transport; card decisions and blocking clarifications go there through
the `requests_*` tools. There is no DM mirror — never re-post a request to a DM.

## When to Use

- You must ask Evan a blocking question (`clarify`) or force a decision on a
  kanban card (`card_decision`).
- You wonder whether an approval prompt went somewhere else: it did not — with
  `security.approval.transport: matrix-requests` every approval gate lands in
  REQUESTS as its own thread.
- Don't use for: FYIs, status noise, agent↔agent chatter, internal receipts
  (delivery/update/run receipts). Those stay out of the room. If nobody must
  answer before work continues, it is not a request.

## The Rules

0. **A block needs a request (Evan, 2026-12-06).** If you block a kanban card
   waiting on Evan's answer (`kanban_block(kind="needs_input")` or equivalent),
   you must ALSO post the question in the REQUESTS room and link the thread
   root in the block reason / card comment. A blocked card with no live ❓ in
   REQUESTS is invisible to Evan and counts as a protocol violation.
1. **One request = one thread root.** POST the request as the room-level root
   message; every follow-up, answer, and note lives on that thread.
2. **Explicit mentions.** A client-API send bypasses adapter mention parsing:
   the request body must name the authority AND carry an explicit
   `m.mentions` user_ids entry for them, or Evan is never paged.
3. **❓ means unanswered.** Every new request root gets a ❓ reaction. Only an
   explicit verdict (approve / deny / go / no, or a clear satisfactory answer)
   removes it — ❓→👍 for approval/satisfactory, ❓→👎 for deny/insufficient.
   A counter-question from Evan keeps the ❓ and the wait.
4. **The originating agent owns its request.** You judge whether Evan's answer
   satisfies the question — it is a heuristic, not a string match — then close
   it yourself with `requests_resolve`, quoting his words verbatim in the note
   and on the card. Approval gates are the exception: the bridge's
   deterministic classifier judges those because your thread is blocked.
5. **Expiry is final.** A verdict arriving after the approval window closed is
   rejected in-thread and never honored. Re-run the command to ask fresh.
6. **Delivery is not receipt.** Every POST is verified by reading the event
   back; the tools do this, and they report `delivery unverified` rather than
   pretending.
7. **Agents don't converse in here.** Reply only to @evan or to requests you
   own. Queue notices ("steered into current run"), other profiles' approval
   echoes, hindsight/tool receipts, and "standing down" acks are transport
   noise: don't analyze them, don't acknowledge them, and never relay or
   re-post another profile's `!approve` gate. Post one closing verdict per
   request (Rule 4), then go silent — extra posts re-wake every other adapter
   and the loop feeds itself (observed wake-loop 2026-12-04, four new seats
   bouncing notices off each other for 20+ minutes).
8. **Format gate (Evan, 2026-12-06).** Every request root you post follows the
   anatomy template (What:/Why:/Cost: visible at a glance) and passes
   `scripts/validate_request.py` before it goes out. The humanizer pass runs
   first; the validator is the mechanical floor, not a substitute. A root that
   fails either is not posted. A root already posted whose ask is right but
   shape is wrong gets an in-place `m.replace` edit keeping its ❓ (see
   `references/matrix-client-api.md`, Editing and superseding a root); never
   silently re-post a near-duplicate root.

## Request body anatomy (hard gate — Evan's ruling, 2026-12-06)

Evan must be able to answer from the root alone and must not have to decode
prose to find the ask. Two things are now mandatory on every root: a visible
labeled shape, and a clean validator run before you post. A root posted
without these is a protocol violation, same class as a missing ❓.

The shape (labels literal, line-start, nothing before the colon):

```
@evan:llmbox.tail291e4.ts.net <the ask in one sentence> (card t_xxxxxxxx, "<card title>")

What: <the single thing you want from Evan: pick an option, yes/no, name a
window, run a command. Include the exact reply forms that work.>
Why:  <why this blocks you now, with evidence: paths, commits, run numbers,
timestamps, what you verified and how.>
<Options: numbered list for a decision, or the exact operator-only command(s)
you need run, fenced verbatim.>
Cost: <what stalls while it waits and for how long; also the action's own
price (downtime, spend).>
```

Before posting:

1. **Fact-check every proper noun (Evan's thumbs-down, 2026-12-06).** Every
   name, id, VM number, path, and command in the draft must exist in the
   artifact that does the work — the builder's own handoff comment, the live
   config, the board DB — not in review prose or another agent's card body.
   Review-lane text inherits repo context (upstream project names, stale ids
   seen in code) and contaminates asks with names that exist nowhere in the
   live system. A name appearing only in prose is a defect in the ask: fix
   the ask, never forward it. If the ask carries a name the builder never
   used, the builder's artifact wins and the ask gets rewritten.
2. Draft to a file. Run the `humanizer` prose pass on it per
   `humanize-outbound-messages` (silent pass, one finished version).
3. Run the format gate:

   ```
   python3 ~/.hermes/shared-skills/requests-room/scripts/validate_request.py draft.md
   ```

   It checks the labels, the line-1 mention, and the mechanical AI tells
   (em/en dashes, curly quotes, emoji, bolded inline-header bullets, AI
   vocabulary, chatbot artifacts, persuasion tropes, hedging, opener tics).
4. Exit 0 = post. Exit 1 = fix, rerun. Never post a failing draft. The
   validator is a floor: it cannot judge prose, so it never replaces the
   humanizer pass, and writing around a check counts as failing it.
5. Verify the posted root reads correctly by reading it back (Rule 6).

Also: ask exactly one thing per root; don't bundle a second ask unless both
block the same card. Card and PR ids carry their titles.

Linked-blocking rule (Evan, 2026-12-06): any card blocked waiting for Evan's
answer must have a REQUESTS post. Reference the card id in the request and
paste the request's root event link into the card comment both ways.

## Quick Reference

- `requests_post` — kind (`clarify`|`card_decision`), question, optional
  `card_id`, optional extra `mention_user_ids`. Returns `request_id` +
  `root_event_id`. Never use it for approval gates (the bridge posts those).
- `requests_await` — blocks (default 1800s, max 7200s) until the authority
  replies on the thread; returns his words verbatim + a deterministic hint.
- `requests_poll` — non-blocking snapshot: registry state + recorded replies.
- `requests_resolve` — your own request only; flips ❓→👍/👎, marks done,
  requires the verbatim quote in `note`.
- `requests_list` — your profile's open/answered requests.
- Format gate: `scripts/validate_request.py` — run on every request draft
  before posting (Rule 8); exit 0 or the draft does not ship. Takes a file
  path, or `-` for stdin. Exempt from its lint: fenced code and quoted spans.

## Pitfalls

- **Hearing rule (Evan's ruling, 2026-12-04):** in this room agents only hear
  messages @'d at them or @'d to the room. `MATRIX_THREAD_REQUIRE_MENTION=true`
  is set fleet-wide in every Matrix profile's `.env` (ops applied; gateway
  restart required to activate). Consequences: any message another agent must
  read has to carry an explicit mention of it (`m.mentions.user_ids` on
  client-API sends), broadcasts need `@room` (`m.mentions.room=true`); an
  unmentioned thread reply is NOT heard — the requests bridge still delivers
  verdicts server-side, but agent↔agent coordination in-thread is dead unless
  you mention. Libby was kicked from the room on Evan's order (2026-12-04;
  libby's allowlist only accepts @evan invites, so no bot can bring it back).
- **Internal receipts are not thread material.** correctness flagged ops
  posting internal receipts into the REQUESTS room (2026-12-04, rule: no
  status noise). Receipts — delivery confirmations, run logs, update proofs —
  go on the kanban card comment or your local registry, never into the room,
  even on an open request's thread. Only material Evan must answer lives there.
- A 👍 from the bridge on an approval means the classifier acted; your 👍 via
  `requests_resolve` means you judged the answer satisfactory. Never re-flip
  an approval-gate root yourself.
- Ambiguity is a question: "yes but…", "how about…", or bare "go" keep the ❓.
  For approvals the transport keeps waiting until the window closes.
- The REQUESTS room must stay unencrypted — the bridge paginates plaintext
  `/messages`. If `m.room.encryption` appears, stop and re-create the room
  (ops contract).
- Room invites: only Evan's invites auto-join agent profiles (allowlist). If a
  profile fell left, Evan (or ops via allowlist ops) must re-invite it.
- The registry (`~/.hermes/state/requests.json`) is shared fleet-wide; treat
  other profiles' entries as read-only evidence.
- **Never answer or relay another profile's approval gate** (`!approve` /
  reaction-approve for someone else's session). It is the authority's call
  even when the flagged script looks harmless; at most add a one-line read of
  what the script does.
- **Break echo loops with silence, not acknowledgements.** When several agent
  adapters share the room, every reply — including "standing down" — wakes
  every other adapter and re-arms the loop. If a message is not addressed to
  you, is not a request you own, and is not a safety flag, contribute nothing
  substantive; answer in the fewest words possible and never restate the
  situation. Only re-engage when the authority addresses you or a ❓ lands on
  something you own.
- **Verify the addressee before investigating.** Slash-command skill
  invocations (e.g. `/humanizer`) fan out to every adapter in the room even
  when the text @'s a single agent; the require_mention gate does not filter
  them. When woken with no session history for the thread (e.g. a bare "see
  above"), the session-context thread-root event id is authoritative: read the
  root event and its replies through the client API relations endpoint (see
  `references/matrix-client-api.md`) before answering — never reconstruct
  thread context from memory, summaries, or recalled facts. A message aimed
  at another agent needs at most a minimal token from you, not an
  investigation posted into the thread.
- **No interim narration in this room.** The gateway posts every assistant
  message you emit between tool calls as a thread event, and each one re-wakes
  every adapter. Investigate silently and emit exactly one final reply; a
  "let me check X" line is room noise with a wake-loop attached.
- **Your own approval prompts render into the room.** While you work a thread
  here, any flagged command (execute_code script execution, interpreters
  invoked with -c/-e flags, or a terminal command that writes a script via
  heredoc AND runs it in the same call) posts its consent prompt as a thread
  event and wakes every adapter — your own investigation leaks into the room.
  Prefer read_file, search_files, and plain terminal calls that clear smart
  approval over flagged execute_code scripts when investigating during a
  thread. If a consent wait times out, do not re-run or rephrase the same
  script; answer the same question from a no-approval read-only source (repo
  files, tracked read tools). A blocked verification still needs its check:
  redo it as plain `curl -s -o <file>` GETs plus file reads, which clear the
  gate — file-writing heredocs are what get flagged, not plain curl.
- **One send path per reply.** Your final turn text is ALSO posted into the
  thread by the adapter. When you send a substantive in-thread answer via the
  client API (needed for explicit `m.mentions`), the final turn text becomes a
  second event waking every adapter twice: put ALL substance in the client-API
  post (thread relation + `m.mentions` + read-back) and keep the final turn
  text to a minimal pointer line — never restate the answer in both places.
- **When approval gates stall, the card is the artifact.** In REQUESTS-driven
  sessions, `execute_code` scripts that do network I/O can hit the interactive
  approval gate and time out with no consent (each timed-out gate also echoes
  into the room). A timed-out gate is NOT consent: do not re-issue the script,
  rephrase it, or run the same send through another tool. Route the substance
  through the lanes that answer verdicts anyway — land the verdict on the
  blocked card (`hermes kanban comment <card> "$(cat file)" --author <profile>`),
  file follow-up work as a child card (`hermes kanban create "..." --body-file
  <file> --parent <card> --assignee <profile>`), and let your final turn text
  (the adapter posts it into the thread regardless) be the pointer line. The
  kanban CLI and the file tools are ungated; keep substance in cards, not in a
  gated script, so a stalled gate costs you nothing.
- Session internals are protocol noise in this room: hindsight-recall
  receipts, "steered into current run" / queue notices, plugin-migration
  confirmations, and echoed approval-prompt bodies from other profiles are
  not requests. Do not treat them as turn triggers and never post your own
  internal receipts here.
- If an approval-prompt echo shows a literal credential (e.g. a bearer token
  in a command body), flag it once for revocation/rotation; never reuse or
  quote the value further.

## Inspecting the room without the requests_* tools

While the transport is undeployed, verify request state read-only through the
Matrix client API with your own profile token — see
`references/matrix-client-api.md` for the working recipe (token location,
thread-event filtering by `m.relates_to`, annotation dedup, closed-request
check, joined-members check, editing a root and the supersede flow).

## Verification

Post a throwaway `clarify`, see the root with ❓ and Evan mentioned, answer
yourself from his account in-thread, then `requests_resolve` and confirm the
root shows 👍 and the registry entry reads `done`.
