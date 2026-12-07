"""Upstream pollers. One adapter per API style, selected by slug.

``gpud`` (the only upstream deployed today, ADR-289) uses conditional GETs:
``If-None-Match`` carrying the daemon's content etag; 304 means "nothing
changed, send nothing". Unknown slugs get a conservative always-refetch
adapter: no conditional, any response counts as a change (the content hash
in the store keeps the served etag stable anyway).
"""

import http.client
from urllib.parse import urlsplit


class FetchError(Exception):
    """Unified fetch failure so the poller backoff catches one type."""


def http_get(url, etag=None, timeout=5.0):
    """Blocking GET returning ``(status, body_bytes_or_None)``.

    304 responses carry no body. Any other non-200 status raises
    ``FetchError``. ``etag``, when present, rides as ``If-None-Match``.
    Implemented on http.client: urllib's opener machinery costs more import
    time than this daemon's whole budget cares for, and http.client gives
    the raw 304 without special-casing.
    """
    parts = urlsplit(url)
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(parts.netloc, timeout=timeout)
    elif parts.scheme == "http":
        conn = http.client.HTTPConnection(parts.netloc, timeout=timeout)
    else:
        raise FetchError(f"unsupported upstream scheme {parts.scheme!r} for {url!r}")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    headers = {"Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        if resp.status == 304:
            return 304, None
        body = resp.read()
        if resp.status != 200:
            raise FetchError(f"upstream returned HTTP {resp.status} for {url!r}")
        return 200, body
    except FetchError:
        raise
    except OSError as exc:  # socket errors, timeouts, DNS, refused connections
        raise FetchError(f"fetch of {url!r} failed: {exc}") from exc
    finally:
        conn.close()


class OpenAICompatModelsAdapter:
    """Conditional poller for OpenAI-compatible /v1/models (gpud leg-1)."""

    def __init__(self, slug, base_url, fetcher=None, timeout=5.0):
        self.slug = slug
        self.base_url = base_url
        self.timeout = timeout
        self._fetcher = fetcher or http_get

    def models_url(self):
        return self.base_url + "/models"

    def conditional_refresh(self, row):
        """Return ``(changed, body_bytes_or_None)`` for one poll.

        Raises ``FetchError`` on any failure; the poller then marks the
        upstream unhealthy and backs off. The conditional etag sent is the
        daemon's own content hash — the same value it serves downstream.
        """
        etag = row.etag if row is not None else None
        status, body = self._fetcher(self.models_url(), etag, self.timeout)
        if status == 304:
            return False, None
        if row is None or row.body is None:
            return True, body
        return body != row.body, body


class AlwaysRefetchAdapter:
    """Fallback for unknown upstream styles: full GET every poll."""

    def __init__(self, slug, base_url, fetcher=None, timeout=5.0):
        self.slug = slug
        self.base_url = base_url
        self.timeout = timeout
        self._fetcher = fetcher or http_get

    def models_url(self):
        return self.base_url + "/models"

    def conditional_refresh(self, row):
        _status, body = self._fetcher(self.models_url(), None, self.timeout)
        return True, body


_OPENAI_COMPAT_SLUGS = {"gpud"}


def adapter_for(slug, base_url, **kwargs):
    """Registry: slug-based adapter selection (leg-3 registers providers here)."""
    if slug in _OPENAI_COMPAT_SLUGS:
        return OpenAICompatModelsAdapter(slug, base_url, **kwargs)
    return AlwaysRefetchAdapter(slug, base_url, **kwargs)
