"""``gateway.standalone``: which profile homes opt out of the host multiplexer.

Moved out of ``hermes_cli/profiles.py`` unchanged. Callers keep importing
``profile_is_standalone`` from the ``hermes_cli.profiles`` facade (re-exported there);
the tests that patch ``hermes_cli.profiles._get_default_hermes_home`` still steer it,
because the lookup below goes through the facade at call time.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from hermes_cli.config_backend import config_cache_version

logger = logging.getLogger(__name__)

#: One signature/result per home: the webhook and
#: api-server callers run :func:`profiles_to_serve` per inbound request, so the reader
#: must not re-parse a profile's config.yaml every time.
_STANDALONE_MEMO: dict[str, tuple[Optional[tuple], Optional[bool]]] = {}
_STANDALONE_WARNED = False

_STANDALONE_DEFAULT_WARNING = (
    "gateway.standalone is ignored on the default profile: it is the host gateway")


def profile_is_standalone(home: Path) -> bool:
    """Does ``home``'s own config.yaml opt this profile out of the host multiplexer
    (``gateway.standalone: true``)? Memoised by file signature. The DEFAULT profile is
    never standalone — it IS the host — and warns once per process if the key is set there."""
    global _STANDALONE_WARNED
    from hermes_yaml import YAMLError
    from hermes_cli.profiles import _get_default_hermes_home  # patch point: late import

    home = Path(home)
    cfg_path = home / "config.yaml"
    key = str(home)
    try:
        signature = config_cache_version(cfg_path)
    except FileNotFoundError:
        signature = None
    except OSError as exc:
        signature = ("stat-error", exc.errno)
        if _STANDALONE_MEMO.get(key) != (signature, False):
            logger.warning("Cannot read gateway.standalone from %s (%s); treating as not standalone",
                           cfg_path, type(exc).__name__)
        _STANDALONE_MEMO[key] = (signature, False)
        return False
    cached = _STANDALONE_MEMO.get(key)
    if cached is not None and cached[0] == signature and cached[1] is not None:
        return cached[1]
    value = None
    if signature is not None:
        from hermes_cli.config import read_user_config_raw
        try:
            cfg = read_user_config_raw(cfg_path) or {}
        except (YAMLError, OSError, UnicodeError) as exc:
            if cached is None or cached[0] != signature:
                logger.warning("Cannot read gateway.standalone from %s (%s); treating as not standalone",
                               cfg_path, type(exc).__name__)
            # Access can recover without changing the signature. None retains the
            # warning receipt without caching a transient failure as config.
            _STANDALONE_MEMO[key] = (signature, False if isinstance(exc, YAMLError) else None)
            return False
        if isinstance(cfg.get("gateway"), dict):
            value = cfg["gateway"].get("standalone")
    result = _standalone_truthy(value)
    if home == _get_default_hermes_home():
        if result and not _STANDALONE_WARNED:
            logger.warning(_STANDALONE_DEFAULT_WARNING)
            _STANDALONE_WARNED = True
        result = False
    _STANDALONE_MEMO[key] = (signature, result)
    return result


def _standalone_truthy(value: object) -> bool:
    """``gateway.standalone`` truthiness via the shared bool parser; only the
    ``gateway:`` section's ``standalone`` key is read (no top-level alias)."""
    from gateway.config import _bool_token
    if isinstance(value, str):
        return _bool_token(value) is True
    return bool(value)
