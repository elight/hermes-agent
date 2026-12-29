"""The DevTools readiness probe is a loopback dial: it must consult no environment at all.

A hermetic test run whose HOME is the guarded Hermes home (the fleet's ``env -i HOME=$SCRATCH
HERMES_HOME=$SCRATCH`` harness shape) used to see ``running_instance()`` answer ``None`` for a
live browser: ``requests`` with ``trust_env=True`` looks up the user's netrc file before every
request, the home-I/O tripwire refused that read under the guarded home, and the probe's
catch-all turned the refusal into "no browser" — a red only in that env shape, invisible when
``HERMES_HOME`` is the default ``$HOME/.hermes``. Same doctrine as ``loopback_request_kwargs``
skipping environment proxies: a loopback CDP endpoint gets no netrc credentials either (a
recycled 127.0.0.1 port must never receive the operator's saved logins).
"""

from __future__ import annotations

import http.server
import os
import threading

import pytest

from tools import browser_launcher as launcher

pytestmark = pytest.mark.platforms("linux")


class _VersionServer(http.server.ThreadingHTTPServer):
    """Answers ``/json/version`` like Chromium's DevTools endpoint, recording each request's
    ``Authorization`` header so a netrc-leaked request is visible to the assertion."""

    def __init__(self):
        recorder = self

        class _Version(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                recorder.authorizations.append(self.headers.get("Authorization"))
                body = b'{"webSocketDebuggerUrl": "ws://127.0.0.1/devtools/browser/source"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        self.authorizations: list[str | None] = []
        super().__init__(("127.0.0.1", 0), _Version)
        threading.Thread(target=self.serve_forever, daemon=True).start()


def test_running_instance_probe_never_reads_the_netrc(tmp_path, monkeypatch):
    """A netrc with a ``default`` entry (the operator's catch-all login) must not reach the
    loopback probe: every recorded request carries no ``Authorization`` header, and
    ``running_instance()`` still finds the live browser on its port."""
    netrc_file = tmp_path / "netrc"
    netrc_file.write_text("default login leak password pw\n", encoding="utf-8")
    netrc_file.chmod(0o600)  # the operator's netrc shape: mode 600
    monkeypatch.setenv("NETRC", str(netrc_file))  # requests' own netrc-location knob

    udd = tmp_path / "browser-profile"
    udd.mkdir()
    server = _VersionServer()
    try:
        port = server.server_address[1]
        (udd / "DevToolsActivePort").write_text(f"{port}\n/devtools/browser/source\n", encoding="utf-8")
        os.symlink(f"host-{os.getpid()}", udd / "SingletonLock")

        found = launcher.running_instance(str(udd))

        assert found is not None and found[0] == port
        assert server.authorizations and all(header is None for header in server.authorizations), (
            f"the loopback probe dialed with netrc credentials: {server.authorizations}")
    finally:
        server.shutdown()
        server.server_close()
