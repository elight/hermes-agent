"""Per-job backup list normalisation (t_cf74c73c).

A cron job's own ``fallback_providers`` list is the operator's explicit ask: a job that
pins its own route — and would otherwise get NO fallback at all — walks exactly this
list when the primary provider fails. It is deliberately NOT the global
``fallback_providers`` config block: Evan's standing policy is that an unattended run
never falls back unless the operator asked for that run's backup, and a per-job list is
that ask while the global chain is not.

Write-time rules (this module):

* The WHOLE list is validated on write. A malformed entry raises; entries are never
  silently filtered. A refused save has nowhere to run; a saved save-with-a-filtered-
  entry would fire at 3am on a route nobody wrote (#100437's whole lesson).
* Valid entries are canonicalized through the same normalizer as the global config
  block (``hermes_cli.fallback_config.get_fallback_chain``), so provider-alias
  collapsing, duplicate-identity dedup, base_url trailing-slash trim and the
  provider+model requirement are shared, not forked (#85235's lesson).
* Tri-state across create_job/update_job: ``None``/``""`` = cleared (job returns to
  the default rule: pinned = no fallback, unpinned = global chain); ``[]`` = stored
  explicit never (a value, not falsey — same lesson as #82010's ``enabled_toolsets``);
  non-empty list = the walk order.

Scheduler-side chain selection lives in ``cron.scheduler._job_fallback_chain``.
"""
from typing import Any, Optional

from hermes_cli.fallback_config import _normalize_provider_id, get_fallback_chain

_SHAPE_ERROR = (
    "fallback_providers must be a list of {provider, model} objects "
    "(base_url optional), e.g. [{'provider': 'custom:gozer', 'model': 'flashnext'}]"
)


def _normalize_job_fallback_providers(value: Any) -> Optional[list[dict[str, Any]]]:
    """Validate and canonicalize a per-job backup list. Raises ValueError when malformed.

    Returns ``None`` for unset/clear (``""`` is the CLI clear sentinel), ``[]`` for an
    explicit never, and a canonical non-empty list otherwise. The CLI parses
    ``--fallback provider=model`` into real entries before this layer; strings other
    than the sentinel are refused here, not parsed — the store only ever holds dicts.
    """
    if value is None:
        return None
    if isinstance(value, str):
        if value.strip():
            raise ValueError(_SHAPE_ERROR)
        return None
    if not isinstance(value, (list, tuple)):
        raise ValueError(_SHAPE_ERROR)
    if not value:
        return []  # explicit never — stored, not dropped
    for entry in value:
        if not isinstance(entry, dict) or not all(
                isinstance(text := entry.get(key), str) and text.strip()
                for key in ("provider", "model")):
            raise ValueError(
                "each fallback_providers entry needs non-empty 'provider' and 'model' "
                f"strings, got: {entry!r}"
            )
    canonical = get_fallback_chain({"fallback_providers": [dict(entry) for entry in value]})
    if not canonical:
        # Entries carried provider+model yet the shared normalizer kept nothing. That
        # cannot happen today; refusing still beats storing [] and calling it a chain.
        raise ValueError(f"fallback_providers could not be normalized: {value!r}")
    # Store canonical provider ids the way the model pin does: 'GPUD' becomes 'gpud', so
    # the list compares clean against _main_model_pin() and the same-backend skip
    # (#85235). Alias duplicates were already collapsed by identity inside the shared
    # normalizer, so re-dedup after this step would be a no-op.
    for entry in canonical:
        entry["provider"] = _normalize_provider_id(str(entry["provider"]))
    return canonical
