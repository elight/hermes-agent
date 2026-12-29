"""In-RAM warm-list store. One entry per upstream slug.

Two validators live side by side, each doing its own job (RFC 9110):

- ``etag`` — the tag this daemon SERVES downstream: a strong ETag computed
  as the md5 content hash of the served bytes (gpud leg-1 parity). Frozen
  contract; it does not move.
- ``upstream_etag`` — the validator the UPSTREAM last issued for those
  bytes (its ``ETag`` response header), echoed verbatim. Conditional polls
  carry THIS value: a tag you invent for yourself is one the upstream can
  never match, and every poll becomes a full refetch (round-1 review B1,
  measured against live gpud).
"""

import hashlib
import threading
from datetime import UTC, datetime


def iso_now():
    """Current UTC time, ISO8601 with explicit Z and microseconds.

    Z-suffixed (not +00:00) so every stamp this daemon emits — health
    ``last_updated`` and the ``X-Model-List-Last-Updated`` header — matches
    the leg-1 gpud style and stays lexicographically sortable.
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def parse_iso(value):
    """Parse an ``iso_now()`` stamp; returns None for None/bad input."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def content_etag(body):
    """Strong ETag from the md5 of the body bytes (leg-1 algorithm)."""
    return f'"{hashlib.md5(body, usedforsecurity=False).hexdigest()}"'


class UpstreamRow:
    """Warm state for one upstream. Mutated only under the store lock."""

    __slots__ = (
        "base_url",
        "body",
        "errors",
        "etag",
        "fetches",
        "last_contact",
        "last_updated",
        "slug",
        "upstream_etag",
        "upstream_ok",
    )

    def __init__(self, slug, base_url):
        self.slug = slug
        self.base_url = base_url
        self.body = None
        self.etag = None  # downstream tag: content hash (frozen contract)
        self.upstream_etag = None  # upstream's own issued tag, echoed on polls
        self.last_updated = None  # content stamp: bumped only when the list changes
        self.last_contact = None  # freshness stamp: bumped on every healthy poll
        self.upstream_ok = None  # None until the first poll completes
        self.fetches = 0
        self.errors = 0

    def snapshot(self):
        return {
            "slug": self.slug,
            "base_url": self.base_url,
            "body": self.body,
            "etag": self.etag,
            "upstream_etag": self.upstream_etag,
            "last_updated": self.last_updated,
            "last_contact": self.last_contact,
            "upstream_ok": self.upstream_ok,
        }


class UpstreamStore:
    """Thread-safe registry of upstream rows (poller writes, HTTP face reads)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._rows = {}

    def register(self, slug, base_url):
        with self._lock:
            self._rows[slug] = UpstreamRow(slug, base_url)

    def slugs(self):
        with self._lock:
            return list(self._rows)

    def get(self, slug):
        """Return the live row (mutate only under the lock) or None."""
        with self._lock:
            return self._rows.get(slug)

    def apply_result(self, slug, *, changed, body, upstream_etag=None):
        """Fold one successful poll into the warm state; returns the new etag.

        ``changed`` True with a body swaps the list, recomputes the content
        etag, and bumps ``last_updated``. A 304 (``changed`` False, no body)
        leaves everything byte-stable. ``upstream_etag`` refreshes the echo
        tag only when the response actually carried one — a 304 without an
        ETag header must not wipe the stored validator. Either way
        ``upstream_ok`` flips True.
        """
        stamp = iso_now()
        with self._lock:
            row = self._rows[slug]
            row.last_contact = stamp
            if upstream_etag is not None:
                row.upstream_etag = upstream_etag
            if changed and body is not None:
                row.body = body
                row.etag = content_etag(body)
                row.last_updated = stamp
            if row.upstream_ok is not True:
                row.upstream_ok = True
            row.fetches += 1
            return row.etag

    def record_error(self, slug):
        """Record a failed poll WITHOUT touching the warm list (stale > empty)."""
        stamp = iso_now()
        with self._lock:
            row = self._rows[slug]
            row.upstream_ok = False
            row.errors += 1
            row.last_contact = stamp

    def snapshot(self, slug=None):
        with self._lock:
            if slug is not None:
                row = self._rows.get(slug)
                return {slug: row.snapshot()} if row is not None else {}
            return {name: row.snapshot() for name, row in self._rows.items()}
