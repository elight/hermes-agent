"""Kernel half-open reaper (``TCP_USER_TIMEOUT``) for dashboard listeners.

A client that vanishes mid-transfer — a sleeping MacBook's dark wake, a dropped Tailscale peer —
leaves the leg ESTABLISHED for minutes: the kernel keeps retransmitting into the void, the socket
buffers accept the bytes, and nothing on the server notices (measured: one leg held 5.5 minutes and
flushed 306 KB to a client that had already given up). ``_WS_SEND_DEADLINE_S`` only fires when a
send *call* blocks, and the kernel happily accepts data into the buffer, so it never covers this.

``TCP_USER_TIMEOUT`` is the protocol-independent cover: the kernel aborts the connection when
sent data stays unacknowledged for N milliseconds. It works whichever keepalive the peer speaks
(none, TCP keepalive, or the WS ping), so it also reaps the zombie legs PR #155 chases. Value is
``dashboard.tcp_user_timeout_s`` (seconds; default 45; 0 disables) — docs in
website/docs/user-guide/configuration.md.

Linux only: macOS/Windows expose no ``socket.TCP_USER_TIMEOUT``, and the platform check goes
through ``hermes_platform`` per the card. Elsewhere this module is a no-op and the WS ping stays
the only cover.
"""

from __future__ import annotations

import logging
import socket

_log = logging.getLogger(__name__)

# Card t_c026612c: the pcap leg died after 5.5 min of retransmits; 45 s reaps it well before the
# next dark wake while staying far above any real-world stall (loopback, tailnet, tunnels).
DEFAULT_TIMEOUT_S = 45.0

# uvicorn binds the listener inside Server.startup(), and 0.54's host/port path never routes
# through Config.bind_socket(), so arming happens after startup returns — see install().
_WRAPPED_ATTR = "_hermes_tcp_user_timeout_installed"


def supported() -> bool:
    """True when this platform can arm TCP_USER_TIMEOUT (Linux; card scope)."""
    from hermes_platform.host.facts import os_family

    return os_family() == "linux" and getattr(socket, "TCP_USER_TIMEOUT", None) is not None


def timeout_ms(dash_cfg: dict) -> int:
    """Milliseconds from ``dashboard.tcp_user_timeout_s``; 0 means disabled.

    Missing/garbage reads as the default (a broken value must not silently disable the reaper);
    anything <= 0 is an explicit disable. Mirrors the fail-open read of the ws_ping settings.
    """
    raw = dash_cfg.get("tcp_user_timeout_s", DEFAULT_TIMEOUT_S)
    if isinstance(raw, bool):
        return int(DEFAULT_TIMEOUT_S * 1000)
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return int(DEFAULT_TIMEOUT_S * 1000)
    if seconds <= 0:
        return 0
    return int(seconds * 1000)


def apply_to_socket(sock, timeout_ms: int) -> bool:
    """Best-effort arm of one socket; never raises (a listener must boot even if the kernel says no)."""
    if sock is None or timeout_ms <= 0:
        return False
    if getattr(sock, "family", None) not in (socket.AF_INET, socket.AF_INET6):
        return False  # e.g. the unix-socket listener branch has no TCP layer
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, timeout_ms)
        return True
    except OSError as exc:
        _log.debug("TCP_USER_TIMEOUT(%d ms) not applied: %s", timeout_ms, exc)
        return False


def install(config, server, dash_cfg: dict) -> bool:
    """Arm the reaper on one uvicorn listener; returns False when it is a no-op.

    Two application points, one seam each:
    * ``config.load`` is wrapped so the resolved ``http_protocol_class`` gets a subclass that arms
      every ACCEPTED socket in ``connection_made`` — the guarantee, kernel-inheritance-independent.
    * ``server.startup`` is wrapped to arm each listening socket after uvicorn has created it, so
      connections already in the backlog inherit the value and the listener itself is inspectable.
    Both wrap instance attributes of objects this repo built, so no uvicorn global is touched, and
    every run path (``serve()``, ``run()``, direct ``startup(sockets=[...])`` as the gateway's
    pre-bound listener in run_api.py does) goes through them.
    """
    ms = timeout_ms(dash_cfg)
    if ms <= 0 or not supported():
        return False

    orig_load = config.load

    def _load() -> None:
        orig_load()
        config.http_protocol_class = _arm_protocol_class(config.http_protocol_class, ms)

    _load.__dict__[_WRAPPED_ATTR] = ms
    config.load = _load

    orig_startup = server.startup

    async def _startup(sockets=None):
        await orig_startup(sockets=sockets)
        for listener in getattr(server, "servers", ()):
            for sock in getattr(listener, "sockets", None) or ():
                apply_to_socket(sock, ms)

    _startup.__dict__[_WRAPPED_ATTR] = ms
    server.startup = _startup
    return True


def _arm_protocol_class(proto_cls, timeout_ms_: int):
    """Subclass the resolved asyncio protocol so each accepted socket is armed at connection_made.

    The stream-protocol shape is honoured (*args/**kwargs): StreamReaderProtocol.connection_made
    takes a second callback argument some protocols forward.
    """
    if getattr(proto_cls, _WRAPPED_ATTR, None) == timeout_ms_:
        return proto_cls

    class _TcpUserTimeoutProtocol(proto_cls):  # type: ignore[misc, valid-type]
        _tcp_user_timeout_ms = timeout_ms_

        def connection_made(self, transport, *args, **kwargs):
            try:
                sock = transport.get_extra_info("socket")
            except Exception:  # health: allow BLE001 — extra_info probing must never break accept
                sock = None
            apply_to_socket(sock, timeout_ms_)
            super().connection_made(transport, *args, **kwargs)

    _TcpUserTimeoutProtocol.__name__ = f"TcpUserTimeout{proto_cls.__name__}"
    _TcpUserTimeoutProtocol.__qualname__ = _TcpUserTimeoutProtocol.__name__
    setattr(_TcpUserTimeoutProtocol, _WRAPPED_ATTR, timeout_ms_)
    return _TcpUserTimeoutProtocol
