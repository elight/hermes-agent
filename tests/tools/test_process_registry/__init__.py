"""Tests for the process registry (split of t_1d91de9b, design t_10dffc0c).

Package split of the former tests/tools/test_process_registry.py monolith so
each topic module stays under the FILE_LINES cap. Modules mirror the
terminal_backends/process_registry_* source boundaries:

- test_systemd_scope: systemd cgroup isolation for gateway-spawned executors.
- test_termination: kill/terminate paths, PID-reuse guard, SIGKILL escalation.
- test_notifications: notification formatting, drain, delegation-batch notices.
- test_reader_streaming: reader output streaming, UTF-8 chunk reassembly.
- test_reader_orphaned: orphaned-stdout-pipe reconciliation and reader loops.
- test_spawn_env: spawn env sanitization, Popen leaks, rewrite compound.
- test_lifecycle_core: registry queries, listing, pruning, tool handler.
- test_stdin_pty: PTY stdin write/submit matrix and stdin helpers.
- test_redaction_hooks: handle-process redaction and transform hooks.
- test_handle_release: finished-session handle release.
- test_checkpoint: checkpoint save/restore.
"""
