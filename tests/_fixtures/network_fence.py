"""The suite-wide external-network fence (see the section history below) and the
``public_dns`` fixture, hosted outside conftest.py for the FILE_LINES ratchet.

Imported by ``tests/conftest.py`` at module import: the fence installs process-wide
exactly as it did when it lived there, and ``public_dns`` registers as a fixture via
the conftest namespace.
"""

from __future__ import annotations

import ipaddress
import socket
import threading

import pytest

# ── External network fence ───────────────────────────────────────────────────
# Unit tests run against fixtures, never a live service. A lookup of any host off this
# machine is refused the way an offline host refuses it, which is the path production
# already handles. Every Python client (httpx, urllib, requests, aiohttp, asyncio)
# resolves through socket.getaddrinfo, so the whole class closes in one place.
#
# The Nous domains were the first instance: a test home has no Nous identity, so a hosted
# connector action minted a REAL guest on the production Portal on every CI run. Every
# other host behaved the same way: building an agent fetched OpenRouter, models.dev and
# model-catalog metadata live, a stand-in agent's title request went to openrouter.ai, and
# verdicts followed whatever those services (or a filtering DNS resolver) answered that day.
#
# Serve what a test needs from a fixture instead: a server on 127.0.0.1, a stubbed
# transport (tests/hermes_cli/anon_portal.py routes httpx at a fake Portal), a seeded
# cache, or a patched resolver seam (``utils.url_safety._getaddrinfo`` for the SSRF
# guards). Address literals resolve without a lookup and stay allowed. Live canaries opt
# in with ``@pytest.mark.live``, the PM tests that download real toolchains and wheels on
# purpose with ``@pytest.mark.allow_network``. Processes a test spawns are outside the fence.
#
# Installed for the whole process at import, not per test: a background thread a test
# started (inventory refresh, memory sync, a metadata probe) outlives the test, and a
# per-test patch left it the gap between one test's teardown and the next one's setup.
_LOCAL_HOST_NAMES = frozenset({"", "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
                               socket.gethostname().lower()})
_REAL_GETADDRINFO = socket.getaddrinfo
_NETWORK_ALLOWED = threading.Event()


def _is_external_host(host) -> bool:
    name = (host.decode() if isinstance(host, bytes) else str(host or "")).lower().rstrip(".")
    if name in _LOCAL_HOST_NAMES or name.endswith(".localhost"):
        return False
    try:
        ipaddress.ip_address(name.strip("[]").split("%", 1)[0])
    except ValueError:
        return True
    return False


def _fenced_getaddrinfo(host, *args, **kwargs):
    if _is_external_host(host) and not _NETWORK_ALLOWED.is_set():
        raise socket.gaierror(
            socket.EAI_NONAME,
            f"test fence: {host!r} is off this machine; serve it from a fixture (local server, "
            "stubbed transport, seeded cache) or mark the test live")
    return _REAL_GETADDRINFO(host, *args, **kwargs)


socket.getaddrinfo = _fenced_getaddrinfo


@pytest.fixture
def public_dns(monkeypatch):
    """The SSRF guard (``utils.url_safety``) resolves every hostname to a public address, and an
    address literal to itself. Only the guard's lookup is served: a client that really connects
    still meets the fence, so nothing leaves the machine."""
    from utils import url_safety

    def resolve(hostname, port=None):
        try:
            address = str(ipaddress.ip_address(hostname))
        except ValueError:
            address = "93.184.216.34"
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, port or 0))]

    monkeypatch.setattr(url_safety, "_getaddrinfo", resolve)
