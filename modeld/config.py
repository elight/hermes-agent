"""Daemon configuration parsed from the environment (card t_2e2779ad).

Only two environment variables matter:

- ``HERMES_MODELD_UPSTREAMS`` — comma-separated ``slug=base_url`` entries,
  e.g. ``gpud=http://192.168.1.97:8080/v1``.
- ``HERMES_MODELD_URL`` — the full URL the daemon listens on, e.g.
  ``http://127.0.0.1:8788``. The bind host stays loopback.
"""

import re
from urllib.parse import urlsplit

DEFAULT_LISTEN_URL = "http://127.0.0.1:8788"
_SLUG_RE = re.compile(r"[A-Za-z0-9._-]+")
ALLOWED_SCHEMES = ("http", "https")


def parse_upstreams(spec):
    """Parse ``slug=base_url[,slug2=base_url2...]`` into an ordered dict.

    Slugs become URL path segments (``/providers/<slug>/models``), so they
    are restricted to ``[A-Za-z0-9._-]+``. Base URLs must be absolute
    http(s) URLs with a host. Raises ``ValueError`` on any malformed entry
    (the daemon refuses to start on bad config rather than half-serving).
    """
    upstreams = {}
    for item in (spec or "").split(","):
        entry = item.strip()
        if not entry:
            continue
        slug, sep, base_url = entry.partition("=")
        slug = slug.strip()
        base_url = base_url.strip().rstrip("/")
        if not sep or not slug or not base_url:
            raise ValueError(
                f"malformed upstream entry {entry!r}; expected slug=http://host:port/prefix"
            )
        if not _SLUG_RE.fullmatch(slug):
            raise ValueError(
                f"invalid slug {slug!r} in upstream entry {entry!r}; "
                "slugs may use letters, digits, dot, underscore, hyphen"
            )
        _validate_base_url(slug, base_url)
        if slug in upstreams:
            raise ValueError(f"duplicate slug {slug!r} in HERMES_MODELD_UPSTREAMS")
        upstreams[slug] = base_url
    return upstreams


def listen_host_port(listen_url):
    """Split the listen URL into (host, port). Host is forced to loopback."""
    parts = urlsplit((listen_url or DEFAULT_LISTEN_URL).strip())
    if parts.scheme != "http" or not parts.netloc:
        raise ValueError(
            f"HERMES_MODELD_URL must be an http:// URL, got {listen_url!r}"
        )
    try:
        port = parts.port
    except ValueError as exc:  # out-of-range port text
        raise ValueError(
            f"HERMES_MODELD_URL has an invalid port: {listen_url!r}"
        ) from exc
    if port is None:
        raise ValueError(
            f"HERMES_MODELD_URL must include an explicit port: {listen_url!r}"
        )
    return "127.0.0.1", port


def _validate_base_url(slug, base_url):
    parts = urlsplit(base_url)
    if parts.scheme not in ALLOWED_SCHEMES or not parts.netloc:
        raise ValueError(
            f"upstream {slug!r} base_url must be an absolute http(s) URL, got {base_url!r}"
        )
    if parts.username or parts.password:
        raise ValueError(f"upstream {slug!r} base_url must not embed credentials")
