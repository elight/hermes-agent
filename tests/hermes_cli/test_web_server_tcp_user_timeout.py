"""``dashboard.tcp_user_timeout_s`` — the kernel half-open reaper (t_c026612c).

A client that vanishes mid-transfer (sleeping-MacBook dark wake, dropped tailnet peer) used to keep
its leg ESTABLISHED for minutes: the kernel retransmitted into the void, the socket buffers accepted
the whole boot response, and nothing noticed (measured: 306 KB flushed to a peer that had given up,
5.5 minutes after it went silent). ``TCP_USER_TIMEOUT`` makes the kernel abort the leg once sent data
stays unacknowledged for N seconds — protocol-independent, so it covers every client and the PR #155
zombie-leg case.

Covered here:
* config parsing (default 45 s, 0 disables, garbage keeps the default);
* the accepted-socket contract, on a real listener (Linux);
* an end-to-end reap: a peer that goes silent MID-RESPONSE inside a fresh user+net namespace (via
  TCP repair mode — unprivileged, no root) must have its leg aborted within timeout + 10 s.
"""

import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import tcp_user_timeout

_CHILD = Path(__file__).resolve().parent / "_tcp_user_timeout_child.py"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_TIMEOUT_S = 2


def _trivial_asgi(scope, receive, send):  # pragma: no cover - never invoked
    pass


@pytest.mark.parametrize(
    "cfg, expected_ms",
    [
        ({}, 45_000),                                # default (card: 45)
        ({"tcp_user_timeout_s": 0}, 0),               # explicit disable
        ({"tcp_user_timeout_s": -3}, 0),              # negatives disable, never arm a nonsense value
        ({"tcp_user_timeout_s": 12.5}, 12_500),       # fractional seconds survive
        ({"tcp_user_timeout_s": "soon"}, 45_000),     # garbage must NOT silently disable the reaper
        ({"tcp_user_timeout_s": True}, 45_000),       # bool is not a duration
    ],
)
def test_timeout_ms_parsing(cfg, expected_ms):
    assert tcp_user_timeout.timeout_ms(cfg) == expected_ms


def test_install_is_noop_when_disabled_or_unsupported(monkeypatch):
    import uvicorn

    config = uvicorn.Config(_trivial_asgi, host="127.0.0.1", port=0, lifespan="off", log_config=None)
    server = uvicorn.Server(config)

    # 0 disables even on a supporting platform.
    assert tcp_user_timeout.install(config, server, {"tcp_user_timeout_s": 0}) is False
    assert not hasattr(config.load, "_hermes_tcp_user_timeout_installed")
    assert not hasattr(server.startup, "_hermes_tcp_user_timeout_installed")

    # An unsupported platform (macOS/Windows) must not wrap anything either.
    monkeypatch.setattr(tcp_user_timeout, "supported", lambda: False)
    assert tcp_user_timeout.install(config, server, {"tcp_user_timeout_s": 45}) is False
    assert not hasattr(config.load, "_hermes_tcp_user_timeout_installed")
    assert not hasattr(server.startup, "_hermes_tcp_user_timeout_installed")


@pytest.fixture()
def _isolate_uvicorn_logging():
    """Undo what building a listener does to the logging tree.

    ``_uvicorn_console_logging`` binds ``JournalStreamHandler(sys.stderr)`` at CALL time and keeps
    the first listener's handler forever. Left in place, that handler points at whichever stderr
    object was current during THIS test, and a later test asserting on its own captured stderr
    sees nothing (this exact cross-test poisoning bit test_web_server_listener_logging when files
    ran out of alphabetical order). Snapshot the uvicorn logger states; restore them after.
    """
    saved = {}
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        lg = logging.getLogger(name)
        saved[name] = (list(lg.handlers), lg.propagate, lg.level)
    yield
    for name, (handlers, propagate, level) in saved.items():
        lg = logging.getLogger(name)
        for handler in [h for h in lg.handlers if h not in handlers]:
            lg.removeHandler(handler)
            try:
                handler.close()
            except OSError:
                pass
        lg.handlers[:] = handlers
        lg.propagate = propagate
        lg.setLevel(level)


@pytest.mark.platforms("linux")
def test_accepted_socket_carries_configured_timeout(monkeypatch, _isolate_uvicorn_logging):
    """Behaviour contract (acceptance #1): a real listener built through the production builder,
    started on loopback, carries the configured value on the listening socket AND on a socket
    accepted from it — which is every client leg, Vory/desktop/web/tailnet alike.
    """
    monkeypatch.setattr("hermes_cli.config.load_config",
                        lambda: {"dashboard": {"tcp_user_timeout_s": 3}})
    from hermes_cli.web_server_lifecycle import build_listener_server

    config, server = build_listener_server(_trivial_asgi, "127.0.0.1", 0,
                                           auth_required=False, lifespan="off")
    if not config.loaded:
        config.load()  # goes through the wrapper, which arms http_protocol_class
    assert getattr(config.http_protocol_class, "_hermes_tcp_user_timeout_installed", None) == 3000

    async def scenario():
        server.lifespan = config.lifespan_class(config)
        await server.startup()
        accepted = client = raw_listener = None
        try:
            listeners = server.servers[0].sockets
            assert listeners, "uvicorn must expose its bound listener"
            listener = listeners[0]
            assert listener.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) == 3000

            # Python 3.14's asyncio wraps the bound socket (asyncio.trsock.TransportSocket has no
            # accept); duplicate the fd and accept through the copy. A blocking create_connection
            # handshakes in the kernel WITHOUT a loop turn, and asyncio's own accept callback only
            # runs when the loop next turns — so this accept() races nobody and returns OUR
            # connection. The timeout keeps it a test failure instead of a hang if that ever changes.
            raw_listener = socket.fromfd(listener.fileno(), listener.family, socket.SOCK_STREAM)
            raw_listener.settimeout(5)
            client = socket.create_connection(("127.0.0.1", listener.getsockname()[1]), timeout=5)
            accepted, _addr = raw_listener.accept()
            assert accepted.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) == 3000
        finally:
            for sock in (accepted, client, raw_listener):
                if sock is not None:
                    sock.close()
            await server.shutdown()

    asyncio.run(scenario())


@pytest.mark.platforms("linux")
def test_silent_peer_is_reaped_within_timeout(tmp_path):
    """End-to-end (acceptance #1b): a peer that goes silent MID-RESPONSE has its leg closed within
    timeout + 10 s. The child runs in a fresh user+net namespace and enters TCP repair mode — the
    kernel stops ACKing — which is the sleeping-laptop signature with no root and no packet filters.
    """
    unshare = shutil.which("unshare")
    if unshare is None:
        pytest.skip("unshare not available")
    probe = subprocess.run([unshare, "-Urn", "true"], capture_output=True, timeout=30,
                           check=False)  # rc is the capability probe's result; handled below
    if probe.returncode != 0:
        pytest.skip("user+net namespaces unavailable: "
                    + probe.stderr.decode(errors="replace").strip()[:200])

    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text(f"dashboard:\n  tcp_user_timeout_s: {_TIMEOUT_S}\n")
    env = dict(os.environ)
    env["HERMES_HOME"] = str(home)
    env["TCPUT_TEST_TIMEOUT_S"] = str(_TIMEOUT_S)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(_REPO_ROOT)

    proc = subprocess.run([unshare, "-Urn", sys.executable, str(_CHILD)], env=env,
                          capture_output=True, text=True, timeout=180,
                          check=False)  # rc/stdout are parsed into the assertion messages below
    line = next((ln for ln in proc.stdout.splitlines() if ln.startswith("TCPUT_RESULT ")), None)
    assert line, (f"child produced no result (rc={proc.returncode}):\n"
                  f"stdout tail: {proc.stdout[-2000:]}\nstderr tail: {proc.stderr[-2000:]}")
    res = json.loads(line[len("TCPUT_RESULT "):])

    assert res["listener_opt_ms"] == _TIMEOUT_S * 1000, f"listener not armed: {res}"
    assert res["outcome"] == "kernel-abort", f"silent peer not reaped within the window: {res}"
    # ETIMEDOUT is the signature of TCP_USER_TIMEOUT; a ConnectionReset would mean something else
    # tore the leg down and the test would no longer be testing the reaper.
    assert res["error"] == "TimeoutError", f"leg died of the wrong cause: {res}"
    # Card budget: reaped within timeout + 10 s. The lower bound keeps the test honest — the
    # handler must survive long enough for the kernel timer to be what killed it, not a fluke.
    assert _TIMEOUT_S / 2 <= res["elapsed_s"] <= _TIMEOUT_S + 10, f"bad reap timing: {res}"
