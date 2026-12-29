"""Dashboard section of DEFAULT_CONFIG (t_c026612c extraction: config_defaults.py was
over its FILE_LINES cap; moved code keeps its cap).

Semantics unchanged — keys and values are exactly what DEFAULT_CONFIG inlined.
"""

DASHBOARD_DEFAULTS = {
    # Visual theme: "default" | "midnight" | "ember" | "mono" | "cyberpunk" | "rose"
    "theme": "default",
    # Process-isolation rollout controls. Read via the raw config loader, so tui_gateway.server
    # also owns explicit defaults.
    "turn_isolation": False,
    "compute_host_heartbeat_secs": 15,
    "compute_host_respawn_max": 3,
    # Token/cost analytics surfaces are hidden by default: the numbers are a local LOWER-BOUND
    # estimate, not billing — only successful main-agent responses with a response.usage count;
    # auxiliary calls, retries, fallbacks and cache writes are missed, so the total can be
    # 10x-100x under the provider bill.
    "show_token_analytics": False,
    # IPs / bounded CIDRs of reverse proxies trusted to supply X-Forwarded-Proto/-For. Loopback
    # always trusted; wildcards and /0 rejected (spoofing guard).
    "trusted_proxies": [],
    # WebSocket keepalive (seconds), NON-loopback binds only; a peer must miss TWO consecutive
    # pongs to fail, inside the ~100 s tunnel cap (web_server_keepalive). Remote: 60 / 40.
    "ws_ping_interval": 20.0,
    "ws_ping_timeout": 20.0,
    # Kernel TCP_USER_TIMEOUT (seconds) armed on every accepted dashboard/gateway socket: a leg
    # whose sent data stays unacknowledged this long is aborted by the kernel itself, so a peer
    # that vanishes mid-transfer (sleeping laptop dark wake, dropped tailnet peer) can no longer
    # pin a half-open leg — and its resumed session's poller thread — for minutes. 0 disables.
    # Linux only (TCP_USER_TIMEOUT); other platforms ignore the key. Docs: user-guide/configuration.
    "tcp_user_timeout_s": 45.0,
    # App-level dead-peer backstop (seconds): close a WebSocket leg that has received NOTHING for this
    # long after the client proved it heartbeats (``gateway.ping`` ~15s desktop/web, bare ``ping``
    # 3-20s Vory). Kernel keepalives and tcp_user_timeout_s above cannot see this case over an overlay
    # (Tailscale's LOCAL daemon answers probes and ACKs data for the vanished far app, so the leg
    # never errors and the session/poller teardown never runs — 2026-12-06 flap incident: one leaked
    # session + notification-poller thread per reconnect). Clients that never heartbeat are never
    # closed by this. 120 = 8 missed desktop pings; 0 disables. Config-only (no env override).
    "ws_ping_idle_s": 120.0,
    # Grace (seconds) before a WS-orphaned gateway session is interrupted/reaped after its
    # client disconnects. 0 = park forever. Env: HERMES_TUI_WS_ORPHAN_REAP_GRACE_S.
    "ws_orphan_reap_grace_s": 20.0,
    # A detached RUNNING turn is only interrupted once its activity clock (API waits, stream
    # tokens, tool heartbeats) has been idle this many seconds; an active turn runs to
    # completion. Default = agent.turn_liveness.timeout_s. 0 = interrupt at grace.
    # See #100325, #98028.
    "ws_orphan_activity_stale_s": 600.0,
    # On gateway boot, close tui/desktop/subagent rows orphaned by a dead gateway (start AND
    # newest message older than HERMES_TUI_SESSION_TTL_S, default 6h) with
    # end_reason='startup_orphan_reap'; otherwise they stay phantom "active" forever.
    # Messaging-gateway and live sessions are never touched; swept rows stay resumable.
    # The ws-orphan grace timer above is in-process, so a gateway restart (update, crash, systemd)
    # leaves disconnected sessions ``ended_at IS NULL`` forever — phantom "active" rows in /resume and
    # dashboards. See #65194.
    "startup_orphan_sweep": True,
    # OAuth gate (engaged when --host is set and --insecure is not), read by the Nous Portal
    # plugin. Env HERMES_DASHBOARD_OAUTH_CLIENT_ID / HERMES_DASHBOARD_PORTAL_URL win when
    # non-empty. Empty client_id = no provider; empty portal_url = production.
    "oauth": {
        "client_id": "",  # agent:{instance_id} — Portal provisions this
        "portal_url": "",
    },
    # Username/password gate (dashboard_auth/basic plugin, no OAuth IDP). Active when username
    # plus password_hash (preferred) or password (hashed in-memory) are set; empty username =
    # no-op. Env HERMES_DASHBOARD_BASIC_AUTH_USERNAME / _PASSWORD_HASH / _PASSWORD / _SECRET /
    # _TTL_SECONDS win when non-empty. secret signs session tokens; empty = random per-process
    # key (sessions die on restart, no multi-worker) — set 32+ random bytes. Hash:
    # plugins.dashboard_auth.basic.hash_password('PW').
    "basic_auth": {
        "username": "",
        "password_hash": "",  # scrypt$...
        "password": "",
        "secret": "",
        "session_ttl_seconds": 0,  # 0 → plugin default (12h)
    },
    "session_token_auth": {"enabled": True},  # session_token plugin: a provisioned HERMES_DASHBOARD_SESSION_TOKEN (literal or file:<path>) authorizes the gated dashboard; enabled: false opts out
    # Drain-control token auth (dashboard_auth/drain plugin): the secret is NOT here (env
    # HERMES_DASHBOARD_DRAIN_SECRET); no-op unless >=256-bit, weak secrets rejected (fail-closed).
    "drain_auth": {"scope": "drain", "min_secret_chars": 43},
    # Public URL (env HERMES_DASHBOARD_PUBLIC_URL): full authority (scheme + host + optional
    # prefix, e.g. https://example.com/hermes) for the OAuth redirect_uri; its hostname is
    # trusted by Host/Origin guards and engages the auth gate when non-loopback. For proxies
    # that don't forward X-Forwarded-Host/-Proto/-Prefix; X-Forwarded-Prefix is then IGNORED on
    # the OAuth path. Empty or malformed (no http(s):// + host, or quote/angle/whitespace chars)
    # = reconstruct from headers.
    "public_url": "",
}
