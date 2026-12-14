# Changelog — elight/hermes-agent

Notable changes to Evan Light's fork of Hermes Agent, newest first.

Version numbers restart from this fork's own stable releases, which are
tagged `elight-stable-*`. The base for this file: `elight-stable-1.0.0-beta`
(2026-12-06) was the last stable line when the rule was set, and
`elight-stable-1.0.1-beta` (2026-12-12) is the in-progress patch line — so
fix-only features land under `1.0.1`, a new feature opens `1.1.0`. The plain
`v1.0.0`–`v1.0.3` tags belong to upstream (NousResearch) releases and are
not our numbers. Sections list what ships when ops cuts the release; the
release tag is applied to the changelog commit at Evan's call. Entries are
recorded from this file's creation onward and are not exhaustive of earlier
history.

## [1.0.1] — pending release

### Fixed

- **Desktop: a watched kanban worker chat opens as a read-only transcript
  instead of a "Couldn't open this session" retry storm.** While the board's
  dispatcher runs a worker chat, the server refuses to open that chat as a
  writable session — only the dispatcher may write, and that guard is
  unchanged (it keys on the stored session's provenance, so the refusal
  holds even after the run ends). Previously every gateway reconnection
  re-sent the doomed open request for every watched tile: measured at about
  171 refusals in 85 minutes, with nothing learned between attempts. Now the
  first refusal opens the stored transcript read-only with an explanation
  (to continue the work, retry or unblock the card on the board), and later
  reconnections refresh the transcript over the read-only path instead of
  re-attempting the refused call. An explicit reopen still probes for a live
  session once. (Card `t_703a9069`; PR
  [#394](https://github.com/elight/hermes-agent/pull/394), merged as
  `23d1eb90b2c455dc2f8c8f361133622c9ab9ec8e` on 2026-12-13.)
