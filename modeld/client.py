"""Leg-3 picker client for the warm-RAM modeld (card t_b1f635f3).

The model picker reads model lists through ``hermes_cli.models.fetch_api_models``.
This module lets that read consult the local ``hermes-modeld`` daemon FIRST
(GET /health, then GET /providers/<slug>/models with a conditional
If-None-Match) so a warmed provider costs the picker loopback milliseconds
instead of a cold round trip to the provider. Frozen contract (architect,
card t_2e2779ad leg 3):

- URL resolution: env ``HERMES_MODELD_URL`` > config ``model_daemon.url``
  (config.yaml) > ``http://127.0.0.1:8788``. Env wins.
- ANY health failure (refused, timeout, non-200, unparseable body) means
  "daemon absent": the caller falls back to the direct probe. The verdict is
  cached for ``_HEALTH_TTL`` seconds — negative results included — so a dead
  daemon costs ONE probe per window, not one per picker open.
- A provider URL is daemon-eligible only when it matches a served
  ``base_url`` after origin normalization (scheme/host lowercase, default port
  stripped) with the path trailing-slash ignored. No loose prefix matching:
  ``/v1/chat`` must NOT match a ``/v1`` upstream, or the picker would receive
  the wrong server's model list.
- Conditional reads: the last (body, ETag) per URL is cached in-process; a
  read inside ``_REUSE_TTL`` (2 s, the daemon's poll cadence — the documented
  "at most 2 s stale" bound) answers locally with zero HTTP; a read past it
  re-reads the daemon with the stored ETag, and a 304 keeps the stored bytes.
  ``force=True`` or the ``force_refresh()`` context (the picker's refresh
  button) skips the reuse window and sends no validator: the daemon is
  re-read directly (it may still answer
  from its own poll-fresh cache, which is ≤ one poll interval behind).
- Budget: health 75 ms + read 150 ms = 225 ms worst case, so the daemon leg
  can never add more than ~250 ms to a picker open before fallback.
- Kill switches, read per call so they take effect without a restart:
  env ``HERMES_MODELD_DISABLE=1`` or config ``model_daemon.enabled: false``
  force the direct path with ZERO daemon traffic.

Module import stays stdlib-only (the daemon package's boot-cost rule): the
config.yaml leg is a lazy function-local import, so importing this client
never drags the hermes_cli stack into a process that does not need it.
``try_get_model_ids`` is the splice entry used by ``fetch_api_models``; it
lazy-imports THE shared payload parser from ``hermes_cli.chat_catalog``.
"""

import contextlib
import contextvars
import json
import os
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

URL_ENV = "HERMES_MODELD_URL"
DISABLE_ENV = "HERMES_MODELD_DISABLE"
DEFAULT_URL = "http://127.0.0.1:8788"

# Latency budget (frozen): a picker open must never lose more than ~250 ms
# to the daemon leg before falling back to the direct probe.
HEALTH_TIMEOUT = 0.075
READ_TIMEOUT = 0.15
_HEALTH_TTL = 5.0
_REUSE_TTL = 2.0

# Test hooks: force a cache age-out without sleeping (HX013-safe).
_HEALTH_TTL_OVERRIDE = None
_REUSE_TTL_OVERRIDE = None

_lock = threading.Lock()
# Health snapshot: when we last probed, whether it answered, and the map of
# normalized served base_url -> slug. None timestamp = never probed.
_health_at = None
_health_ok = False
_health_slugs: dict[str, str] = {}
# Reuse cache: normalized base_url -> (monotonic_at, body_bytes, etag).
_reuse: dict[str, tuple[float, bytes, "str | None"]] = {}

# Picker-refresh scope: readers inside skip the reuse window and send no
# stored validator (an explicit refresh re-reads the daemon itself). Threads
# spawned outside (background warmers) keep reuse allowed — contextvars do
# not propagate into threading.Thread bodies, which is exactly the split.
_force_refresh: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "hermes_modeld_force_refresh", default=False)


@contextlib.contextmanager
def force_refresh(enabled: bool = True):
    """Scope in which modeld reads bypass the <=2s reuse window (picker Refresh)."""
    token = _force_refresh.set(bool(enabled))
    try:
        yield
    finally:
        _force_refresh.reset(token)


def reset_state_for_tests():
    """Drop all cached state (tests and the splice fixtures call this)."""
    global _health_at, _health_ok, _health_slugs
    with _lock:
        _health_at = None
        _health_ok = False
        _health_slugs = {}
        _reuse.clear()


def _health_ttl():
    return _HEALTH_TTL if _HEALTH_TTL_OVERRIDE is None else _HEALTH_TTL_OVERRIDE


def _reuse_ttl():
    return _REUSE_TTL if _REUSE_TTL_OVERRIDE is None else _REUSE_TTL_OVERRIDE


def _config_block() -> dict:
    """The ``model_daemon`` config.yaml block; {} when absent or unreadable.

    Lazy import keeps the module stdlib-only at import time; read per call so
    a config flip takes effect without a restart (load_config_readonly is
    ~265 us on its own cache, far under the budget).
    """
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        block = cfg.get("model_daemon")
        return block if isinstance(block, dict) else {}
    except Exception:  # health: allow BLE001 -- no config is just "no overrides"
        return {}


def _daemon_url(block: dict) -> str:
    raw = os.environ.get(URL_ENV, "")  # health: allow HX002 -- daemon-URL override, env beats config (frozen leg-3 contract)
    env = raw.strip()
    if env:
        return env
    cfg_url = str(block.get("url") or "").strip()
    return cfg_url or DEFAULT_URL


def _disabled(block: dict) -> bool:
    if block.get("enabled") is False:
        return True
    raw = os.environ.get(DISABLE_ENV, "")  # health: allow HX002 -- kill-switch read per call so it works without a restart
    return raw.strip().lower() not in ("", "0", "false", "no", "off")


def _normalize_url(raw: str):
    """Normalize to ``scheme://host[:port]/path`` for eligibility matching.

    Lowercases scheme/host, fills and strips default ports, drops the path's
    trailing slash, ignores query/fragment. Returns None for anything that is
    not a plain http(s) URL with a host.
    """
    try:
        parts = urlsplit(str(raw).strip())
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            return None
        host = (parts.hostname or "").lower()
        if not host:
            return None
        port = parts.port
        default_port = 443 if scheme == "https" else 80
        if port is None or port == default_port:
            netloc = host
        else:
            netloc = f"{host}:{port}"
        path = (parts.path or "").rstrip("/")
        return f"{scheme}://{netloc}{path}"
    except ValueError:  # malformed host/port text
        return None


def _probe_health(url_base: str):
    """GET /health -> {normalized served base_url: slug}, or None = absent."""
    request = urllib.request.Request(
        url_base.rstrip("/") + "/health", method="GET")
    try:
        with urllib.request.urlopen(request, timeout=HEALTH_TIMEOUT) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:  # health: allow BLE001 -- refused/timeout/bad JSON all mean "daemon absent"
        return None
    if not isinstance(payload, dict):
        return None
    rows = payload.get("serves")
    if not isinstance(rows, list):
        return None
    served = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        slug = row.get("slug")
        base = row.get("base_url")
        if not isinstance(slug, str) or not isinstance(base, str):
            continue
        target = _normalize_url(base)
        if target:
            served[target] = slug
    return served


def _slug_for(target: str, url_base: str):
    """Slug serving ``target``, or None (daemon absent / URL not served)."""
    global _health_at, _health_ok, _health_slugs
    with _lock:
        if _health_at is not None and time.monotonic() - _health_at < _health_ttl():
            return _health_slugs.get(target) if _health_ok else None
    served = _probe_health(url_base)
    with _lock:
        # Record the probe either way: negative results earn the same cache
        # window, so a dead daemon is probed once per window, not per open.
        _health_at = time.monotonic()
        _health_ok = served is not None
        _health_slugs = served or {}
        return served.get(target) if served else None


def _read_models(url_base: str, slug: str, target: str, stored_etag):
    """GET /providers/<slug>/models, conditionally when a cached tag exists."""
    headers = {"Accept": "application/json"}
    if stored_etag:
        headers["If-None-Match"] = stored_etag
    request = urllib.request.Request(
        url_base.rstrip("/") + f"/providers/{slug}/models", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=READ_TIMEOUT) as resp:
            body = resp.read()
            etag = resp.headers.get("ETag")
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            new_tag = exc.headers.get("ETag")
            with _lock:
                hit = _reuse.get(target)
                if hit is None:
                    return None
                _reuse[target] = (time.monotonic(), hit[1], new_tag or hit[2])
                return hit[1]
        return None
    except Exception:  # health: allow BLE001 -- timeout/refused mid-read: caller goes direct
        return None
    with _lock:
        _reuse[target] = (time.monotonic(), body, etag)
    return body


def try_get_models_body(base_url, force: bool = False):
    """Warm model-list bytes for ``base_url``, or None = go direct.

    Never raises and never blocks longer than HEALTH_TIMEOUT + READ_TIMEOUT
    past a cached verdict. ``force=True`` (or the :func:`force_refresh`
    context) skips the reuse window and omits the stored validator (picker
    refresh semantics).
    """
    try:
        return _try_get_models_body(base_url, force or _force_refresh.get())
    except Exception:  # health: allow BLE001 -- the daemon leg must never break the picker
        return None


def try_get_model_ids(base_url, force: bool = False):
    """Parsed model ids from the warm daemon, or None = run the direct probe.

    Parses with ``chat_catalog.model_ids_from_payload_data`` — THE same
    payload parser as the direct probe, so daemon rows are byte-for-byte the
    direct rows. An empty list is authoritative (an upstream with zero chat
    models is a real answer). Never raises: garbage/undecodable bodies yield
    None like any other miss.
    """
    try:
        from hermes_cli.chat_catalog import model_ids_from_payload_data

        body = try_get_models_body(base_url, force=force)
        if not body:
            return None
        data = json.loads(body.decode("utf-8", "replace"))
        if not isinstance(data, dict):
            return None
        return model_ids_from_payload_data(data)
    except Exception:  # health: allow BLE001 -- any daemon-leg weirdness means go direct
        return None


def _try_get_models_body(base_url, force: bool):
    if not base_url:
        return None
    target = _normalize_url(base_url)
    if target is None:
        return None
    block = _config_block()
    if _disabled(block):
        return None
    now = time.monotonic()
    if not force:
        with _lock:
            hit = _reuse.get(target)
            if hit is not None and now - hit[0] < _reuse_ttl():
                return hit[1]
    url_base = _daemon_url(block)
    slug = _slug_for(target, url_base)
    if slug is None:
        return None
    stored_etag = None
    if not force:
        with _lock:
            hit = _reuse.get(target)
            stored_etag = hit[2] if hit is not None else None
    return _read_models(url_base, slug, target, stored_etag)
