"""The daemon itself: per-upstream pollers + the loopback HTTP read face.

Shape: one plain thread per upstream runs the poll loop (blocking
http.client inside, so no event-loop machinery and no third-party deps);
a ThreadingHTTPServer serves the warm lists. Threads keep the cadence math
honest and keep the import graph — and therefore boot — tiny.
"""

import json
import logging
import re
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from modeld import __version__
from modeld.adapters import FetchError, adapter_for
from modeld.store import UpstreamStore, parse_iso

log = logging.getLogger("modeld")

MODELS_PATH_RE = re.compile(r"^/providers/([A-Za-z0-9._-]+)/models$")


def etag_matches(header_value, current_etag):
    """RFC 9110 weak comparison: ``*`` matches, ``W/`` prefixes are ignored.

    Absent/garbage-free token lists are compared opaque-string-wise after
    unquoting — deliberately lenient so a client round-tripping our own
    strong tag always lands on 304.
    """
    if not header_value:
        return False
    value = header_value.strip()
    if value == "*":
        return True
    for token in value.split(","):
        token = token.strip()
        if token.upper().startswith("W/"):
            token = token[2:].strip()
        if token.startswith('"') and token.endswith('"'):
            token = token[1:-1]
        else:
            continue  # bare (unquoted) tags are not valid; skip them
        if token == current_etag.strip('"'):
            return True
    return False


def _iso_utc(stamp):
    parsed = parse_iso(stamp)
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ") if parsed else None


class ModeldRequestHandler(BaseHTTPRequestHandler):
    """GET /health and GET /providers/<slug>/models. Everything else 4xx."""

    protocol_version = "HTTP/1.1"  # keep-alive: leg-3 clients reuse connections
    # Idle keep-alive sockets are dropped after this long: socketserver
    # applies the timeout to the socket in setup(), and
    # BaseHTTPRequestHandler closes the connection cleanly when the
    # request-line read times out. Without it, one idle/half-dead
    # keep-alive client pins a handler thread forever (review M3).
    timeout = 15.0

    # -- plumbing ---------------------------------------------------------
    def log_message(self, format, *args):
        log.debug("%s %s", self.address_string(), format % args)

    def _send(
        self, status, body=b"", content_type="application/json", extra_headers=()
    ):
        # send_response_only (not send_response): no Server/Date lines. The
        # whole point of this face is minimal bytes on the hot path.
        self.send_response_only(status)
        for name, value in extra_headers:
            self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    # -- routes -----------------------------------------------------------
    def do_GET(self):
        self._route()

    def do_HEAD(self):
        self._route()

    def _route(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            return self._health()
        match = MODELS_PATH_RE.match(path)
        if match:
            return self._models(match.group(1))
        if path in ("/", "/models", "/v1/models"):
            body = json.dumps(
                {
                    "error": "not_found",
                    "endpoints": ["/health", "/providers/<slug>/models"],
                }
            ).encode("utf-8")
            return self._send(404, body)
        return self._send(404, json.dumps({"error": "not_found"}).encode("utf-8"))

    def _health(self):
        now = time.time()
        serves = []
        # One locked snapshot for the whole payload: every row's fields are
        # a consistent pair, never torn across a poller swap (review M2).
        for slug, snap in self.store.snapshot().items():
            contact = parse_iso(snap["last_contact"])
            age_s = (now - contact.timestamp()) if contact else None
            serves.append(
                {
                    "slug": snap["slug"],
                    "base_url": snap["base_url"],
                    "etag": snap["etag"],
                    "last_updated": snap["last_updated"],
                    "age_s": age_s,
                    "upstream_ok": snap["upstream_ok"],
                }
            )
        return self._send(200, json.dumps({"serves": serves}).encode("utf-8"))

    def _models(self, slug):
        snap_map = self.store.snapshot(slug)
        if not snap_map:
            return self._send(
                404, json.dumps({"error": "unknown slug"}).encode("utf-8")
            )
        # One locked snapshot: the body served and the etag beside it are
        # guaranteed to belong to each other, never torn by a poller swap
        # (review M2).
        snap = snap_map[slug]
        body = snap["body"]
        if body is None:
            # Known upstream with no warm list yet (cold, or down since boot):
            # a 503 tells leg-3 "go direct" — never an empty 200 masquerade.
            return self._send(
                503, json.dumps({"error": "no warm list yet"}).encode("utf-8")
            )
        inm = self.headers.get("If-None-Match")
        etag = snap["etag"]
        last_updated = _iso_utc(snap["last_updated"]) or ""
        identity = (("ETag", etag), ("X-Model-List-Last-Updated", last_updated))
        if etag and etag_matches(inm, etag):
            # 304 carries the identity headers and nothing else.
            self.send_response_only(304)
            for name, value in identity:
                self.send_header(name, value)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send(200, body, extra_headers=identity + (("Cache-Control", "no-cache"),))

    def do_POST(self):
        self._method_not_allowed()

    def do_PUT(self):
        self._method_not_allowed()

    def do_DELETE(self):
        self._method_not_allowed()

    _MAX_DRAIN = 8 << 20  # 8 MiB; a bigger "request body" is trolling, not talking

    def _method_not_allowed(self):
        # Drain (and discard) any request body BEFORE answering: leftover
        # bytes would be parsed as the next request on a keep-alive socket
        # (review M3).
        self._drain_body()
        self._send(405, json.dumps({"error": "method not allowed"}).encode("utf-8"))

    def _drain_body(self):
        """Read-and-discard the request body, or give up and close the conn."""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            self.close_connection = True  # cheap chunk framing is not worth it
            return
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return  # nothing is framed as a body
        try:
            remaining = int(raw_len)
        except ValueError:
            self.close_connection = True  # cannot trust the framing at all
            return
        if remaining > self._MAX_DRAIN:
            self.close_connection = True
            return
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 1 << 16))
            if not chunk:
                self.close_connection = True  # client stopped mid-body
                return
            remaining -= len(chunk)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        try:  # best effort: mark daemon traffic low-latency on Linux
            import socket

            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_PRIORITY, 6)
        except OSError:
            pass
        super().server_bind()


class ModeldDaemon:
    """Owns the store, the per-upstream poller threads, and the HTTP face."""

    def __init__(
        self,
        upstreams,
        *,
        host="127.0.0.1",
        port=8788,
        poll_interval=2.0,
        max_backoff=30.0,
        fetch_timeout=5.0,
        adapters=None,
    ):
        self.upstreams = dict(upstreams)
        self.poll_interval = float(poll_interval)
        self.max_backoff = float(max_backoff)
        self.fetch_timeout = float(fetch_timeout)
        self.store = UpstreamStore()
        self._adapters = dict(adapters or {})
        self._threads = {}
        self._stop = threading.Event()
        for slug, base_url in self.upstreams.items():
            self.store.register(slug, base_url)
            self._adapters.setdefault(
                slug, adapter_for(slug, base_url, timeout=self.fetch_timeout)
            )
        self._server = _Server((host, port), self._make_handler())
        self._http_thread = None

    def _make_handler(self):
        # socketserver instantiates handlers positionally, so bind the store
        # on a per-daemon handler subclass instead of passing constructor kwargs.
        return type(
            "BoundModeldRequestHandler", (ModeldRequestHandler,), {"store": self.store}
        )

    # -- lifecycle --------------------------------------------------------
    @property
    def port(self):
        return self._server.server_address[1]

    def poll_slugs(self):
        return sorted(self._threads)

    def start(self):
        # modeld IS the whole ExecStart process: no profile ContextVars exist to carry, and it is
        # stdlib-only, so spawn_context_thread() would drag the agent package into the boot closure.
        # health: allow HX012 -- standalone daemon, nothing to carry (both threads below).
        self._http_thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._http_thread.start()
        for slug in self.upstreams:
            # health: allow HX012 -- same standalone-daemon rationale as the HTTP thread.
            thread = threading.Thread(
                target=self._poll_loop,
                args=(slug,),
                name=f"modeld-poll-{slug}",
                daemon=True,
            )
            self._threads[slug] = thread
            thread.start()
        log.info(
            "hermes-modeld %s serving %s on port %d (cadence %.1fs)",
            __version__,
            ",".join(self.upstreams) or "(no upstreams)",
            self.port,
            self.poll_interval,
        )
        return self

    def stop(self):
        self._stop.set()
        for thread in self._threads.values():
            thread.join(timeout=self.fetch_timeout + 1.0)
        self._server.shutdown()
        self._server.server_close()

    def close(self):
        """Release the listening socket without the serve/stop dance (--once)."""
        self._server.server_close()

    def install_signal_handlers(self):
        """SIGTERM/SIGINT stop the daemon (main thread only)."""
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_a: self._stop.set())

    def wait(self):
        """Block until stopped (installs signal handlers first)."""
        self.install_signal_handlers()
        while not self._stop.wait(3600.0):
            pass

    # -- one-shot (smoke) --------------------------------------------------
    def run_once(self):
        """Poll every upstream exactly once and return; exit nonzero on failure."""
        failures = []
        for slug in self.upstreams:
            if not self._poll_once(slug):
                failures.append(slug)
        return failures

    # -- polling -----------------------------------------------------------
    def _poll_loop(self, slug):
        interval = self.poll_interval
        first = True
        while not self._stop.is_set():
            # First pass runs immediately so /health and warm lists populate
            # right away; after that we sleep the (possibly backed-off) step.
            if not first:
                if self._stop.wait(interval):
                    return
            first = False
            ok = self._poll_once(slug)
            if ok:
                interval = self.poll_interval
            else:
                interval = min(interval * 2.0, self.max_backoff)

    def _poll_once(self, slug):
        row = self.store.get(slug)
        adapter = self._adapters[slug]
        was_ok = row.upstream_ok
        try:
            changed, body, upstream_etag = adapter.conditional_refresh(row)
        except (FetchError, OSError) as exc:
            self.store.record_error(slug)
            if was_ok is not False:
                log.warning("upstream %s unhealthy: %s", slug, exc)
            return False
        self.store.apply_result(
            slug, changed=changed, body=body, upstream_etag=upstream_etag
        )
        log.debug(
            "upstream %s poll: %s",
            slug,
            "304 not-modified"
            if body is None
            else ("200 list updated" if changed else "200 bytes unchanged"),
        )
        if was_ok is False:
            log.info("upstream %s healthy again", slug)
        elif changed:
            log.info(
                "upstream %s list updated (etag %s, %d bytes)",
                slug,
                self.store.get(slug).etag,
                len(body or b""),
            )
        return True
