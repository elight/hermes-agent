# Smoke test plan: nr-merged-main on test Hermes

This is the list of things a person has to look at before a new `nr-merged-main`
commit can go to production. Each case is something Evan actually does with
Hermes. Each one says what to click, what should appear, and what counts as a
failure.

Anything a script can check is not this plan's job. Since the 2026-12-05
amendments most of these cases also run **automated**: the scripted browser
suite (`tests/smoke/`, Playwright, no LLM in the runner — the app under test
talks to a fake model endpoint with scripted replies) runs on every staging
deploy and nightly, per track. What this plan keeps: it is the plan of record
for what each case *should* look like, the coverage map below, and the
judgement checks only a person can make (does the reply make sense, does the
page look right). Per Evan's rule the PM hand-tests only the change being
deployed — never the whole app.

## Where this fits

Three branches in `elight/hermes-agent` matter here:

- `main` is production. It only moves by merging an `nr-merged-main` commit
  that passed this plan.
- `upstream-main` is a plain copy of NousResearch's `main`. We never commit to it.
- `nr-merged-main` is `main` with `upstream-main` merged in. When an upstream
  change breaks something, the fix lands here through a normal PR and CI.

`hermes update` only merges `nr-merged-main` (short: `nmm`) into `main` when
every commit on `main` is already in `nmm` **and** the automated smoke suite
is green on that exact commit in direwolf (track `nmm`) **and** the PM passed
every change that is new in it. A pass counts for one commit SHA only. A new
commit needs a new run. A green run on one track never counts for the other.

## Before you start

- **Test Hermes** is the test copy of Hermes on this VM, at
  `https://llmbox.tail291e4.ts.net:10119`. It runs as the `hermes-test` profile, so
  nothing you do there touches production (`:9119`). How it gets deployed is in
  [`deploy/RUNBOOK.md`](../deploy/RUNBOOK.md).
- **Check you are testing the right commit.** Read the `commit` field in
  `/home/claude/work/hermes-agent-test/SOAK.json`, the file the deploy script
  writes to say what is on the test slot. It must equal the `nr-merged-main` SHA
  you were asked to test. If it doesn't, stop: every result below would be for
  the wrong commit.
- **Sign-in.** Test Hermes asks for a username and password. They are in the
  test profile's `.env` (`HERMES_DASHBOARD_BASIC_AUTH_USERNAME` / `_PASSWORD`).
  Fill them from the vault. Never paste them into a card or a chat.
- **Use a fresh browser session** (no cookies from a previous run), so case 1
  really tests sign-in.
- **One screenshot per case**, taken at the "what should appear" moment. A case
  with no screenshot is a failed case, whatever happened.
- Every chat message below starts with `smoke` so the test sessions are easy
  to find and delete afterwards.

## How to record the result

Automated runs: the suite posts every run to direwolf — track, SHA tested,
time, per-test results, the Playwright report, per-test event logs, and the
staging server log for the run's window. `hermes update` reads direwolf; a
green run on one track never counts for the other track.

Human passes (the change being deployed): record pass, fail, or skipped (with
the reason), the screenshot, and the SHA from `SOAK.json`. A case that half
works is a fail. Write down what you saw. Don't round it up to a pass. A
failed case opens a card naming the case, the SHA and the screenshot.

## Automated coverage map (Amendment 8)

Suite code lives in `tests/smoke/` (spec list and runner contract in
`tests/smoke/README.md`). This is the honest map of what the suite covers
per case, per fork feature group, and per plugin — including what it does
**not** cover, so nobody mistakes a green track for full coverage.

| Case | Automated status | Spec / gap |
| --- | --- | --- |
| 1 start a chat | scripted | `specs/40-chat-journey` — reply nonce proves the scripted provider answered (fork group: providers) |
| 2 tool call | scripted | `specs/50-tool-call` — fake model issues a real `terminal date -u`; output round-trips into the reply |
| 3 kanban board | partial | `specs/60-dashboard-kanban` loads the board and asserts column labels exactly (`In Progress`, not `Running`). Card create / comment / drag / archive **not scripted** — a mutating test needs a proven delete path first; the human pass covers those steps |
| 4 dashboard pages | scripted (render level) | `specs/20-navigation`, `specs/30-pages`, `specs/60-dashboard-kanban`; "does the data look right" stays human |
| 5 resume a session | scripted | `specs/70-sessions-resume` — SKIPs with a recorded reason while the deployed web bundle predates the control (stale-dist card t_dd76388f) |
| 6 Matrix in/out | not scripted | no Matrix bot on the staging VMs; never point a test profile at production's bot. Needs a staging-only bot before this can run |
| 7 scheduled job | partial | cron page render scripted in `specs/60-dashboard-kanban`; create / Trigger now / pause / delete **not scripted** (needs a seeded job); human pass covers them |
| 8 model switch | partial | models page lists the active model (in `60`); the full switch-and-verify journey **not scripted** |
| 9 stop + reconnect | scripted | `specs/90-stop-reconnect`; plus `specs/95-gateway-death` (SIGKILL the gateway, chat recovers) for the gateway fork group |

Fork feature groups (`docs/fork-patches.md`): kanban board reads (`60`),
gateway (`90`, `95`), providers (`40`, `50`, `60`), cron page (`60`).
**Not covered** (tracked on card t_7071a1d6): kanban deliverable gate,
respawn guard, healer, review lane, notifier, logging. Matrix group: no
staging bot (row above).

Plugins (Amendment 8 set: fallback-notice, kanban-board-pause,
kanban-one-card, llm-controls, push plugins to a fake endpoint, …):
**not covered yet** — tracked on card t_7071a1d6, which is gated on the
plugin-repo card (t_d2eac8a5) because staging must install plugins from a
repo before their behaviour can be pinned and tested.

Rule (checked at review): a new fork patch or plugin with user-visible
behaviour needs a smoke test in the same PR.

---

## Case 1: Open the web UI and start a chat

**Steps**
1. Open `https://llmbox.tail291e4.ts.net:10119` in a fresh browser session.
2. Sign in with the test credentials.
3. Click **Chat** in the left sidebar.
4. Click the new-chat button (labelled "Start a new chat session").
5. Click inside the chat pane, type
   `smoke 1: reply with the word ready and nothing else` and press Enter.

The dashboard's chat pane is the real Hermes terminal UI (the same one
`hermes --tui` shows), drawn inside the page. It looks like a terminal, not a
message app. That's expected.

**What should appear**
- The sign-in page, then the dashboard with the "Hermes Agent" header and the
  sidebar.
- The chat page with the terminal pane showing a fresh session and a prompt
  line you can type in. Keystrokes appear as you type.
- Your message, then a reply that streams in and says `ready`.

**Failure**
- No sign-in page (the site opens without asking for a password), or the
  password is refused.
- A blank page, a stuck spinner ("Loading chat…" for more than 30 seconds), a
  red error banner, or a terminal pane that stays black or ignores typing.
- Garbled terminal output: text overlapping, lines wrapped at the wrong
  width, or boxes drawn with junk characters.
- The message sends but no reply arrives within 60 seconds, the reply stops
  halfway, or text shows twice.
- The page shows raw code, broken layout, or untranslated keys (such as
  `app.nav.chat`) where words should be.

## Case 2: Run a tool call

**Steps**
1. In the same chat, send:
   `smoke 2: use the terminal to run "date -u" and tell me the result`.
2. If Hermes asks for approval, choose to allow it once (arrow keys and Enter
   in the chat pane).
3. Wait for the reply.

**What should appear**
- A tool-call block for the terminal command appears in the conversation while
  it runs, and it shows the command `date -u`.
- If an approval prompt appears, it names the command and your choice is
  taken.
- The block shows the command's output, and the final reply gives a UTC date
  and time that matches now (within a few minutes).

**Failure**
- No tool block appears and the model answers from memory with a made-up date.
- The tool block hangs (spinning more than 60 seconds), or shows an error
  instead of output.
- The approval prompt doesn't appear when it should, or choosing an option
  does nothing.
- The tool output and the final answer disagree.

## Case 3: Use the kanban board

**Steps**
1. Click **Kanban** in the sidebar.
2. Use the board picker to create a board called `smoke` (or switch to it if it
   is already there).
3. In the **Triage** column, use "Create task in this column" and make a card
   titled `smoke 3 card`. Leave it unassigned.
4. Click the card to open it. Type `smoke comment` in the comment box and press
   Enter.
5. Drag the card from **Triage** to **Todo**.
6. Close the card, then Archive it.

**What should appear**
- The board loads with its columns (Triage, Todo, Ready, In Progress, Blocked,
  Review, Done) and no load error.
- The new card shows up in Triage straight away, marked unassigned.
- The card detail shows the title, status, your comment, and an event list.
- After the drag the card sits in Todo, and still sits there after you click
  **Refresh**.
- After you archive it, the card disappears unless "Show archived" is ticked.

**Failure**
- "Failed to load Kanban board", or the tab is missing from the sidebar.
- The card doesn't appear, appears in the wrong column, or appears twice.
- The comment doesn't show up, or shows up only after a page reload.
- The drag snaps back, or the card jumps back after Refresh.
- Anything shows up on the production board (`hermes-agent`). The test board
  must never touch production.

## Case 4: Open the dashboard

**Steps**
1. Click through each of these sidebar pages in turn: **Sessions**,
   **Analytics**, **Models**, **Logs**, **Cron**, **Skills**, **Config**,
   **System**.
2. On each page, wait until loading finishes and look at the whole page.
3. Look at the status strip (Gateway Status, Active Sessions).

**What should appear**
- Every page loads its own content: lists, charts or forms with real data from
  the test profile (the Case 1 and 2 sessions show up in Sessions and
  Analytics).
- The gateway status reads a normal state (Running, or Off if the test profile
  runs no gateway). It doesn't read "Start failed" or "Heartbeat stale".
- Layout, icons and theme look like production's dashboard.

**Failure**
- Any page is blank, stuck loading, or shows an error box.
- A page shows data that is clearly production's (production profiles,
  production sessions, production cron jobs) instead of the test profile's.
- Broken layout: overlapping panels, missing icons, unreadable text, untranslated
  keys.
- A sidebar entry that is in production is missing here, with no upstream
  change that explains it.

## Case 5: Resume an old session

**Steps**
1. Click **Sessions**.
2. Find the Case 1 chat (search `smoke 1` if the list is long) and open it.
3. Click **Resume in Chat**.
4. Send: `smoke 5: what was the first thing I asked you in this chat?`

**What should appear**
- The session opens and shows the earlier messages in order, including the
  Case 2 tool block.
- Resume in Chat opens the chat page with that conversation loaded, not a
  new empty one.
- The reply correctly says the first request was to reply with the word
  "ready".

**Failure**
- The old session is missing from the list, or opens empty.
- Messages are out of order, duplicated, or the tool block is gone.
- Resume opens a new blank chat, or the model has no memory of the earlier
  messages.

## Case 6: Matrix message in and out

**Matrix** is the chat app Evan uses to talk to Hermes from his phone. This case
checks that a message gets from Matrix to Hermes and the reply gets back.

**Only run this if the test profile has its own Matrix bot.** As of this plan
(2026-12-05) the `hermes-test` profile has no Matrix platform set up, so this
case is recorded as `skipped: no test bot`. That is not a pass, and the record
must say it. Never point the test profile at production's Matrix bot to make
this case run: two Hermes instances on one bot account steal each other's
messages.

**Steps (once a test bot exists)**
1. From a Matrix client, open a direct message with the test bot.
2. Send `smoke 6: reply with the word pong`.
3. Then on the test dashboard, open **Sessions** and find that conversation.

**What should appear**
- The bot shows a typing indicator, then replies `pong` in the same room
  within 60 seconds.
- The conversation shows up in Sessions with Matrix as its source.

**Failure**
- No reply, a reply in the wrong room, or two replies.
- The reply comes from the production bot instead of the test bot.
- The session doesn't appear on the test dashboard.

## Case 7: Create and run a scheduled job

**Steps**
1. Click **Cron**.
2. Create a job named `smoke 7` with the prompt
   `reply with the word scheduled`, a schedule far in the future (for example
   once a day at 03:00), and local delivery.
3. Click **Trigger now** on the new job.
4. Wait for it to finish, then open its last run.
5. Pause the job, then delete it.

**What should appear**
- The job appears in the list with the schedule you set and a sensible "Next"
  time.
- After Trigger now, "Last" updates and the run output says `scheduled`.
- Pause changes its state to paused. Delete removes it from the list.

**Failure**
- The job can't be saved, or saves with a different schedule than you typed.
- Trigger now does nothing, or the run never finishes or ends in an error.
- A "Scheduler last ticked … ago" warning banner, or an "Overdue since" time
  on a job that shouldn't be overdue.
- The job shows up on production's cron list.

## Case 8: Switch the model mid-chat

**Steps**
1. Open **Chat** and start a new chat.
2. Open the side panel ("Show side panel (model + sessions)") and pick a
   different model from the one shown.
3. Send `smoke 8: which model are you?`

**What should appear**
- The model list loads and shows the providers the test profile has.
- After picking, the panel shows the new model.
- The reply arrives (the model's answer about itself doesn't matter, only that
  the reply works), and Sessions shows that session under the model you
  picked.

**Failure**
- The model list is empty or doesn't open.
- The pick doesn't stick (it falls back after you send), or sending fails
  with a provider or auth error.
- Sessions shows a different model than the one you picked.

## Case 9: Stop a reply and reconnect

**Steps**
1. In a chat, send `smoke 9: count slowly from 1 to 200, one number per line`.
2. While it is still streaming, click in the chat pane and press Ctrl+C
   (the terminal UI's "stop the turn" key).
3. Send `smoke 9: say done`.
4. Reload the browser page (F5) and go back to the same chat.

**What should appear**
- Streaming stops within a few seconds of Ctrl+C, and the text so far stays
  on screen. The chat session itself stays open.
- The next message gets a normal reply (`done`).
- After the reload the chat reconnects by itself (or after one click on
  "Reconnect chat") and shows the whole conversation.

**Failure**
- Ctrl+C does nothing, closes the whole session, or the reply keeps going in
  the background and shows up later.
- The chat is stuck after stopping: new messages don't send, or no reply comes.
- After the reload the conversation is gone, or the reconnect banner never
  clears.

---

## After the run

- Delete the `smoke` sessions (Sessions page, select, delete), and archive the
  `smoke` board's cards, so the next run starts clean and case 5 can't pick up
  an old run's session.
- Any failed case: the person running the plan opens a card per the run card's
  rules, naming the case, the SHA and the screenshot.

## Not in this plan (goes to the test suite)

These can be checked without a person, so they belong in scripts and CI, not here:

- `/api/health` answers 200, and the unit is up (already covered by
  `deploy/soak-probe.sh`).
- `/api/*` refuses requests with no sign-in; the sign-in endpoint accepts the
  right password and refuses a wrong one.
- Every sidebar route returns its page without a server error.
- Kanban, sessions, cron and config API calls return the right shape.
- The deployed SHA matches the `nr-merged-main` SHA under test.
- Every commit on `main` is already in `nr-merged-main`.

If a case in this plan starts failing in a way a script could have caught,
add the script and take the check out of this plan.

## Open questions for Evan

1. Are cases 7 (scheduled job), 8 (model switch) and 9 (stop and reconnect)
   the right three to add to the six from the card? They are my picks from the
   dashboard's main pages. Swap in anything you do more often (Files, Skills,
   the desktop app, the TUI).
2. Should the test profile get its own Matrix bot so case 6 can run? Until it
   does, case 6 is always `skipped: no test bot`. If you think Matrix is
   too important to skip, then a skipped case 6 should block the merge.
