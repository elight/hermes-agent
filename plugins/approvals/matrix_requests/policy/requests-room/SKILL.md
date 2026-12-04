---
name: requests-room
description: Route every ask for Evan through the Matrix REQUESTS room.
version: 0.1.0
author: Evan Light (elight), Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [matrix, approvals, requests, escalation, fleet-policy]
    related_skills: []
---

# REQUESTS Room Skill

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
- Don't use for: FYIs, status noise, agent↔agent chatter. Those stay out of
  the room. If nobody must answer before work continues, it is not a request.

## The Rules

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
- Orphans: `scripts/requests_orphan_scan.py` (cron) flags stale or expired
  requests to Evan. It never judges satisfaction and never flips emoji.

## Pitfalls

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

## Verification

Post a throwaway `clarify`, see the root with ❓ and Evan mentioned, answer
yourself from his account in-thread, then `requests_resolve` and confirm the
root shows 👍 and the registry entry reads `done`.
