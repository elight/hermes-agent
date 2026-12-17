# local-plugins

House plugins that live in this repo instead of patching core. Plugins are the
preferred vehicle for house behaviour where the plugin surface allows it.
(`kanban-duplicate-gate`, PR #20, proposes this layout and is still open at the
time of writing — a proposal, not yet a merged precedent.)

> **Merging into this directory deploys nothing.** No installer, setup script,
> or reconciler in this repo references `local-plugins/` — verified 2026-11-30:
> zero `git grep` hits outside this directory and its own tests, and no
> `kanban-board-pause` entry in `~/.hermes/plugins/.install-metadata.json`.
> What lands here is the *version-controlled source of truth* for the plugin
> body. The route that copies it to `~/.hermes/plugins/` (from this fork's
> checkout, its own plugin repo, or a reconciler payload) is an open decision
> for Evan, tracked as a follow-up card. Until that route exists, the live
> estate runs copies maintained by hand — which is exactly the drift this
> directory exists to end.

Layout per plugin: `plugin.yaml` + code + `README.md`. Tests go in
`tests/plugins/test_<plugin>.py` and drive the plugin from this directory
(copy it into a hermetic temp `HERMES_HOME/plugins/`, enable it in the temp
config, load through real discovery — see
`tests/plugins/test_kanban_duplicate_title_gate.py` for the pattern).

## Data-migration convention (mandatory for stateful plugins)

A plugin that writes a state file **must ship its format migration in the
same change as the format change**. The 2026-11-28 `kanban-board-pause`
incident (estate-wide plugin push introduced an envelope format whose
validator rejected the pre-envelope files a still-running old-generation
process kept writing; `/kanban-resume` failed live) is why this is a rule and
not a suggestion:

1. **Version the file.** The current format carries an explicit `version`
   number, and every format bump bumps it in the same commit that adds the
   migration. Write migrations as single steps (`N -> N+1`) and apply the
   chain in a loop, so the oldest accepted dialect always walks forward to
   the current version — never a one-step lookup that assumes a specific
   input shape. An explicit version the reader does not recognize (older
   than its chain, or from the future) is unrecognizable state, not a
   migration input guess.
2. **The reader accepts N and N-1 — permanently.** Desktop and web controls
   (and any long-lived process that survives the push) make mixed plugin
   generations a *steady state*, not a transition window. A one-shot
   "migrate once on upgrade" is not sufficient: an old writer is still alive
   and will write its old dialect at any time. Legacy reads must keep working
   forever (or until the last old writer is known dead — default: forever).
3. **Rewrites are atomic and best effort.** Temp file + `os.replace`; a failed
   rewrite never fails the read and never touches the original file.
4. **A state file is never deleted as a repair.** Repair means rewrite-forward
   or an operator decision; the code keeps the data.
5. **Unrecognizable state keeps the plugin's fail-safe doctrine** (for
   kanban-board-pause: treat as paused), and the error message names the file
   path so the operator can find and fix it.
6. **Tests cover the triangle:** current format reads; legacy format reads
   *and is rewritten forward on disk*; junk/future-version fails safe with the
   path in the error; migration never deletes the state file.

## Restart rule after an update

State-format tolerance is what makes mixed generations *survivable*; restarting
the processes is what ends the mixed state.

- **Gateways are already handled by the update path.** `hermes update` stops
  every gateway running from the install at the commit point and restarts the
  same set once dependencies are prepared — see
  `hermes_cli/update_cmd_posix_pause.py` (Linux/macOS) and
  `hermes_cli/update_cmd_windows.py` (Windows pause-before-fetch). If a
  gateway is drained-but-still-busy, the update records a pending restart;
  honour it.
- **Anything outside the install set is not.** Processes like `hermes-webui`,
  dashboards, or externally supervised servers are not stopped or restarted by
  `hermes update`. After an update that changes a plugin's state format (or
  any code a long-lived process imports lazily), **manually restart each such
  process** before considering the update done. The 2026-11-28 incident's
  writer was exactly one of these: a hermes-webui server up since the previous
  update, importing new-tree modules into an old process.
