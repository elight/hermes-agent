"""Upstream pollers. One adapter per API style, selected by slug.

``gpud`` (the only upstream deployed today, ADR-289) uses conditional GETs:
``If-None-Match`` carrying the validator gpud itself last issued (the
``ETag`` response header of the previous fetch); 304 means "nothing
changed, send nothing". Unknown slugs get a conservative always-refetch
adapter: no conditional, any response counts as a change (the content hash
in the store keeps the served etag stable anyway).
"""

import http.client
from urllib.parse import urlsplit


class FetchError(Exception):
    """Unified fetch failure so the poller backoff catches one type."""


def http_get(url, etag=None, timeout=5.0):
    """Blocking GET returning ``(status, body_bytes_or_None, etag_header)``.

    304 responses carry no body. Any other non-200 status raises
    ``FetchError``. ``etag``, when present, rides as ``If-None-Match`` and
    MUST be the validator this URL last issued — upstreams only honour
    their own tags. The third slot is the response's ``ETag`` header (from
    200s and 304s alike; None when absent), to echo on the next poll.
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
        resp_etag = resp.headers.get("ETag")
        if resp.status == 304:
            return 304, None, resp_etag
        body = resp.read()
        if resp.status != 200:
            raise FetchError(f"upstream returned HTTP {resp.status} for {url!r}")
        return 200, body, resp_etag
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
        """Return ``(changed, body_bytes_or_None, upstream_etag_or_None)``.

        Raises ``FetchError`` on any failure; the poller then marks the
        upstream unhealthy and backs off. The conditional sent is the
        validator UPSTREAM issued last (``row.upstream_etag``), never our
        own content hash: gpud fingerprints canonical rows (ADR-289), so an
        md5-of-bytes tag can never match and every poll refetches the full
        list (review B1). The response's ETag header rides back so the
        store keeps the echo fresh.
        """
        etag = row.upstream_etag if row is not None else None
        status, body, resp_etag = self._fetcher(self.models_url(), etag, self.timeout)
        if status == 304:
            return False, None, resp_etag
        if row is None or row.body is None:
            return True, body, resp_etag
        return body != row.body, body, resp_etag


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
        _status, body, resp_etag = self._fetcher(self.models_url(), None, self.timeout)
        return True, body, resp_etag


_OPENAI_COMPAT_SLUGS = {"gpud"}


def adapter_for(slug, base_url, **kwargs):
    """Registry: slug-based adapter selection (leg-3 registers providers here)."""
    if slug in _OPENAI_COMPAT_SLUGS:
        return OpenAICompatModelsAdapter(slug, base_url, **kwargs)
    return AlwaysRefetchAdapter(slug, base_url, **kwargs)
