"""tui_gateway server test suite (split of the t_37fdfa6e monolith).

Topic modules mirror the RPC/behaviour families of tui_gateway.server; shared doubles
live in _helpers.py, package-wide autouse fixtures in conftest.py.

- test_session_turn_isolation: session context + compute-host turn isolation
- test_profile_scoped_cwd: profile-scoped discovery and cwd precedence
- test_transport_frames_usage_ticker: frame writes, usage ticker, verbose events
- test_dispatch_battery_voice_chat: dispatch/config batteries, voice-chat gestures
- test_toolsets_history_projection: toolset loading, resume history projection
- test_session_resume_display_runtime: resume display and stored runtime
- test_config_sync_make_agent: model sync, startup runtime, make_agent kwargs
- test_ws_orphan_session_close: orphan reaping and session-close teardown
- test_session_title_truncate_guard: titles, event routing, truncate guards
- test_notification_poller_prompt_run: poller loops, completion delivery
- test_session_row_config_setup: session rows, config.set, setup checks
- test_slash_completion_model_switching: slash completion, model switching
- test_personality_compress_slash_exec: personality, compress, slash.exec
- test_attach_catalog_rollback: uploads, catalog, rollback/restore
- test_session_steer_redirect_info: steer/redirect, inflight, session.info
- test_prompt_submit_history_truncate: history versions, marker merges, truncation
- test_interrupt_agent_build: interrupts, wake leases, agent-build waits
- test_model_switch_mirror_compress: deferred switches, mirror slash
- test_session_create_profile_db: create races, profile-db routing
- test_session_branch: branch seeding and compensation
- test_model_options_submit_build: model options/key save, build window
- test_active_sessions_most_recent_verification: active list, most_recent, status
- test_agent_build_kwargs_poller_delivery: max_turns reads, poller delivery
- test_attach_bytes_worker_close: byte uploads, slash-worker lifecycle
- test_idle_reaper_session_overrides: idle reap, trim, session overrides
- test_billing_subscription: billing state, subscription RPCs
- test_get_usage: usage readouts and runtime fallback
- test_tts_voice_stream_clarify: tts stream, barge-in, clarify
- test_persist_message_branch_seed: user-message persistence, branch seeds
- test_save_cfg_personality_truncate: config save comments, truncate offsets
- test_prompt_submit_row_id_rewind: real-SessionDB row-id resolves, rewinds
- test_persist_live_system_prompt: system-prompt persistence
- test_workspace_move_profile_backend: workspace move, bound-profile backends
"""

# Three sibling modules (test_completion_cwd_profile_fallback, test_profile_resume_cwd,
# test_profile_resume_cwd_persist) import this helper through the package facade; it
# lives in _helpers with the rest of the shared doubles.
from ._helpers import _write_profile_cfg
