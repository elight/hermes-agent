"""The exit codes a Kanban worker dies with, and what each one books.

Leaf module (t_fce58510): it imports nothing, so the cheap entrypoints that must quote a code —
the managed-worker exec (``agent.managed_worker``, still a bare ``sys.executable -m``) and
the claim submitter (``hermes_cli.kanban_worker_client``, ``-P -m`` since t_5fb601f5) can read it
without dragging in ``hermes_cli.kanban_db`` (whose package init costs ~1.3 s there).
``hermes_cli.kanban_db`` re-exports the first three, which is what every existing caller already
imports, and that file is over the FILE_LINES ratchet so the vocabulary had to move out anyway —
which is also why a new code is read from THIS module, not added to that frozen facade.
``_exit_code_kind`` in ``hermes_cli.kanban_db_dispatch.worker_exit_evidence`` is the table that
reads them.

All four are codes the WORKER chose at the moment of death, which is the only signal the
dispatcher trusts: a dead process's crash text is the worker's own output plus a one-line owner
note, and t_de9e74d4 round 2 measured that the diagnostic words appear only where a card bug could
quote them.
"""

from __future__ import annotations

# Worker exit "provider rate-limited": released WITHOUT counting a failure (the
# breaker must never trip on a throttle). 75 == BSD EX_TEMPFAIL.
KANBAN_RATE_LIMIT_EXIT_CODE = 75

# Worker exit "provider rejected the configuration": credential revoked (401/403), model gone
# (404), TLS chain broken — a retry cannot fix it, so the dispatcher parks the card blocked on
# the FIRST occurrence instead of spending ``failure_limit`` identical spawns. 78 == BSD EX_CONFIG.
KANBAN_TERMINAL_PROVIDER_EXIT_CODE = 78

# Worker exit "I lost the wire to my owner": the owner holds this attempt's result and the worker
# can no longer report it, so the outcome is genuinely unknown and the card did nothing wrong.
# Released WITHOUT counting a failure and never parked (a host stall is not a card bug — the
# systemic rule would otherwise sticky-park every card whose worker died in the same stall, which
# is what the 2026-12-04 wave did), then respawned on the shared cooldown. 79: ``sysexits.h`` ends
# at 78, and this code was unused repo-wide before t_fce58510.
KANBAN_OWNER_WIRE_LOSS_EXIT_CODE = 79

# Worker exit "my session ran out of compressible context": the turn ended with the typed
# ``compression_exhausted`` bit set (#98722) — the transcript is at the context cap and the
# compressor has nothing left to give. A retry cannot heal it either way: the next spawn replays
# the same transcript into the same wall. The dispatcher therefore PARKS the card on the FIRST
# occurrence, with a hand-off comment naming the session to resume from, and charges no failure
# against it (t_f93d5df2; card t_99bebf2e item 4). PR elight/hermes-agent#292 (the refund +
# anti-deadlock valve) makes this exit rare; genuinely incompressible content at the cap still
# reaches it. 80: unused repo-wide before t_f93d5df2.
KANBAN_COMPRESSION_EXHAUSTED_EXIT_CODE = 80
