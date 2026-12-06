"""Child process for ``test_silent_peer_is_reaped_within_timeout`` — runs INSIDE a fresh
user+net namespace (``unshare -Urn``) with ``HERMES_HOME`` pointing at a one-key config.yaml.

The listener is built through the production path (``build_listener_server`` -> ``load_config`` ->
``tcp_user_timeout.install``) and served on loopback. The client drains 64 KiB (ACKs flowing), then
enters TCP_REPAIR mode: the kernel stops ACKing anything, which is the sleeping-MacBook signature
without root or packet filters.

The response bytes are pushed with ``loop.sock_sendall`` on the accepted transport socket rather
than ASGI body sends: uvicorn's h11 ``send()`` buffers the whole body into the transport without
backpressure (measured: 64 MiB "completed" into a dead peer), so only a kernel-level send parks the
handler while the peer is silent — and the kernel ``TCP_USER_TIMEOUT`` abort is what wakes it. The
handler's verdict is snapshotted BEFORE ``server.shutdown()`` could fabricate a teardown, so a
broken build reads "never" and goes red honestly.

Prints one line: ``TCPUT_RESULT {json}``.
"""

import asyncio
import faulthandler
import json
import os
import signal
import socket
import subprocess
import sys
import time

TCP_REPAIR = 19  # linux/tcp.h; CPython's socket module does not expose it
TIMEOUT_S = float(os.environ.get("TCPUT_TEST_TIMEOUT_S", "2"))
TOTAL_BYTES = 64 * 1024 * 1024
CHUNK = 1024 * 1024
DRAIN_BEFORE_SILENCE = 64 * 1024
# The kernel fires at TIMEOUT_S; the child waits with slack past the parent's +10 s budget so a
# "never" verdict is the child's honest observation, not a premature give-up.
WAIT_S = TIMEOUT_S + 14

transports: list = []
T0 = time.monotonic()


def mark(msg: str) -> None:
    print(f"MARK {time.monotonic() - T0:7.2f} {msg}", file=sys.stderr, flush=True)


async def scenario() -> int:
    results: dict = {}
    headers_sent = asyncio.Event()

    from hermes_cli.web_server_lifecycle import build_listener_server

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/octet-stream")]})
        mark("app: headers sent")
        headers_sent.set()
        # Bounded poll (30 s cap): the handler must not proceed to send until the
        # transport is captured; a range-bound poll loop is the sanctioned shape.
        for _ in range(3000):
            if transports:
                break
            await asyncio.sleep(0.01)
        sock = transports[0].get_extra_info("socket")
        # Python 3.14 hands out asyncio.trsock.TransportSocket here, which deliberately hides
        # send()/recv() (the data plane is transport-only). A fromfd() duplicate is a real socket
        # on the SAME kernel file description, so it shares the armed TCP_USER_TIMEOUT. It is
        # already non-blocking (asyncio set that on the description).
        raw = socket.fromfd(sock.fileno(), sock.family, sock.type, sock.proto)
        mark(f"app: pushing {TOTAL_BYTES // (1024 * 1024)} MiB via sock_sendall")
        loop = asyncio.get_running_loop()
        blob = b"x" * CHUNK
        sent = 0
        try:
            while sent < TOTAL_BYTES:
                await loop.sock_sendall(raw, blob)
                sent += len(blob)
                if sent % (8 * CHUNK) == 0:
                    mark(f"app: sent {sent // (1024 * 1024)} MiB")
            results["outcome"] = "completed"  # the whole body delivered: the reaper never fired
        except BaseException as exc:  # forensics: any teardown is the reap signal
            results["outcome"] = "kernel-abort"
            results["error"] = type(exc).__name__
            mark(f"app: sock_sendall raised {type(exc).__name__} after {sent} bytes")
        finally:
            try:
                raw.close()
            except OSError:
                pass
        results["sent"] = sent
        results["aborted_at"] = time.monotonic()

    config, server = build_listener_server(app, "127.0.0.1", 0, auth_required=False, lifespan="off")
    if not config.loaded:
        config.load()

    # Capture layer on TOP of the armed protocol class (install() wrapped load() above): proves the
    # wraps compose, and hands the handler the live transport.
    armed_class = config.http_protocol_class
    results["armed_ms"] = getattr(armed_class, "_hermes_tcp_user_timeout_installed", None)

    class _Capturing(armed_class):
        def connection_made(self, transport, *args, **kwargs):
            transports.append(transport)
            super().connection_made(transport, *args, **kwargs)

    config.http_protocol_class = _Capturing

    server.lifespan = config.lifespan_class(config)
    await server.startup()
    listener = server.servers[0].sockets[0]
    results["listener_opt_ms"] = listener.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT)

    mark(f"listener up opt={results['listener_opt_ms']}ms armed={results['armed_ms']}")
    client = socket.create_connection(("127.0.0.1", listener.getsockname()[1]), timeout=10)
    client.sendall(b"GET /stream HTTP/1.1\r\nHost: localhost\r\n\r\n")
    # Wait on the handler actually having started to send (event, not clock): the
    # leg must be live and streaming before we induce kernel-side silence.
    await asyncio.wait_for(headers_sent.wait(), 10)
    mark(f"headers seen; transports={len(transports)}")
    client.settimeout(10)
    received = 0
    try:
        while received < DRAIN_BEFORE_SILENCE:
            got = client.recv(DRAIN_BEFORE_SILENCE)
            mark(f"recv -> {len(got)} bytes (total {received})")
            if not got:  # EOF: server finished/closed — nothing left to drain
                results["recv_eof"] = True
                break
            received += len(got)
    except OSError as exc:
        results["recv_error"] = type(exc).__name__
        mark(f"recv raised {type(exc).__name__} after {received} bytes")
    client.setsockopt(socket.IPPROTO_TCP, TCP_REPAIR, 1)
    results["received_before_silence"] = received
    results["silent_since"] = time.monotonic()
    mark(f"TCP_REPAIR entered (silent). received={received}")

    deadline = results["silent_since"] + WAIT_S
    while "aborted_at" not in results and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    if "aborted_at" not in results:
        results["outcome"] = "never"
        results["elapsed_s"] = time.monotonic() - results["silent_since"]
        mark(f"wait window expired with NO abort (elapsed {results['elapsed_s']:.1f}s)")
    else:
        results["elapsed_s"] = results["aborted_at"] - results["silent_since"]
        mark(f"handler torn down after {results['elapsed_s']:.2f}s (outcome={results['outcome']})")

    # Snapshot BEFORE shutdown: with no reaper, shutdown's graceful cancel would fabricate a
    # teardown and make a broken build look reaped.
    final = dict(results)
    mark("server.shutdown start")
    await server.shutdown()
    mark("server.shutdown done")
    try:
        client.close()
    except OSError:
        pass
    print("TCPUT_RESULT " + json.dumps(final), flush=True)
    return 0


def main() -> int:
    signal.alarm(150)  # a sideways scenario must never hang the parent
    # If anything wedges, dump every task's stack before the alarm so a hang is diagnosable
    # from the parent's captured stderr instead of being a mystery rc.
    faulthandler.enable()
    faulthandler.dump_traceback_later(120, exit=True)  # generous: counts slow CI imports too
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    # 127.0.0.1/8 is usually pre-assigned in a fresh netns; the failure is benign either way.
    subprocess.run(["ip", "addr", "add", "127.0.0.1/8", "dev", "lo"], check=False)
    return asyncio.run(scenario())


if __name__ == "__main__":
    sys.exit(main())
