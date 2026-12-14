"""Config-server lookup for ``mcp.servers.*`` and the /reload mcp live-session refresh (``methods_tools``).

Bodies are rebound onto server.py's globals (method_ctx.bind_module) and reference them bare.
The bodies are byte-identical to the ones they were cut out of in ``methods_tools`` (FILE_LINES
split, t_55558e4f); they resolve every shared helper (``_tools_mod``, ``_err``, ``_sessions`` ...)
off the server namespace at runtime, exactly like the plugin-command/plugin-servers siblings.
"""

from __future__ import annotations

from .method_ctx import bind_module


def _mcp_server_rows():
    config_servers = _tools_mod("hermes_cli.mcp_config")._get_mcp_servers()
    return _tools_mod("tui_gateway.mcp_rpc_helpers").server_configs_with_sources(config_servers)


def _mcp_named_server(rid, params):
    """(name, servers, None) for a configured server, else (name, servers, 4064 error)."""
    name, servers = _str_arg(params, "name"), _mcp_server_rows()[0]
    return name, servers, None if name in servers else _err(rid, 4064, f"server '{name}' not found")


def _mcp_plugin_write_error(rid, name: str, plugins: dict):
    if (plugin := plugins.get(name)) is not None:
        return _err(rid, 4090, f"server '{name}' is provided by plugin '{plugin}' and cannot be modified")
    from hermes_cli.config_backend import ConfigIgnoredError, user_config_ignored  # before .env
    return _err(rid, 4001, str(ConfigIgnoredError())) if user_config_ignored() else None


def _mcp_config_server_or_error(rid, params):
    name, servers, err = _mcp_named_server(rid, params)
    if err:
        return name, servers, err
    return name, servers, _mcp_plugin_write_error(rid, name, _mcp_server_rows()[1])


def _mcp_reload_confirm_required() -> bool:
    """``approvals.mcp_reload_confirm`` from disk config; True (safe) on any failure."""
    try:
        cfg = _tools_mod("hermes_cli.config").load_config()
        approvals = cfg.get("approvals") if isinstance(cfg, dict) else None
        return bool(approvals.get("mcp_reload_confirm", True)) if isinstance(approvals, dict) else True
    except Exception:
        return True


def _refresh_live_sessions(home=None, *, preserve_prefix: bool = False,
                           plugin_note: tuple[str, str] | None = None) -> None:
    """Rebuild live sessions' cached tool snapshots from the registry and push session.info (agents
    never re-read the registry). The MCP pool is process-global, so refreshing only the requester
    would leave sibling sessions on stale tools until /new — and a request without a resolvable
    session_id (desktop passes ``activeSessionId ?? undefined``) would refresh nothing while still
    answering "reloaded". ``enabled_override`` re-resolves toolsets so a server enabled this session
    (config or a just-installed plugin) is in the session's ``tool_call`` scope.

    ``home``: only sessions of that profile home (a session with no ``profile_home`` belongs to the
    launch home). ``preserve_prefix``: append-only rebuild inside a live conversation. ``plugin_note``:
    ``(plugin_key, text)`` queued once per session for its next tool result or turn
    (``agent/plugin_live_notes.py``)."""
    from agent.onboarding_session import carry_onboarding_toolset
    from hermes_constants import hermes_home_key
    want = hermes_home_key(home) if home is not None else None
    with _sessions_lock:
        live = [(sid, sess) for sid, sess in _sessions.items() if sess.get("agent") is not None and (
            want is None or hermes_home_key(sess.get("profile_home") or get_process_hermes_home()) == want)]
    refresh = _tools_mod("agent.tool_snapshot").refresh_agent_mcp_tools
    for sid, sess in live:
        agent = sess["agent"]
        try:
            with _session_profile_runtime_scope(sess):
                enabled = carry_onboarding_toolset(_load_enabled_toolsets(getattr(agent, "platform", None)), agent)
                disabled = _load_disabled_toolsets()
                refresh(agent, enabled_override=enabled, disabled_override=disabled,
                        quiet_mode=True, preserve_prefix=preserve_prefix)
        except Exception as _exc:
            logger.warning("Failed to refresh cached agent tools (session %s): %s", sid, _exc)
        if plugin_note:
            _tools_mod("agent.plugin_live_notes").queue_plugin_notice(agent, *plugin_note)
        _emit("session.info", sid, _session_info(agent, sess))


def refresh_plugin_sessions(home, plugin_key: str, note: str) -> None:
    """A plugin just went live in ``home``: append its MCP tools to that profile's open chats (deferred
    behind tool_search, so the model-facing tool array is unchanged) and queue ``note``, replacing an
    older one for ``plugin_key``, for their next tool result or turn. Called by
    ``hermes_cli.plugins_activation.load_and_go_live``."""
    _refresh_live_sessions(home, preserve_prefix=True, plugin_note=(plugin_key, note) if note else None)


def register(server) -> None:
    """Rebind this module's helpers onto ``server`` (bodies then run bare against its globals)."""
    bind_module(globals(), server)
