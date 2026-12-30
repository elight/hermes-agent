"""Custom-provider ``extra_body`` matching for agent init, fallback swaps, and aux requests."""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from hermes_cli.providers import custom_provider_aliases, get_provider


logger = logging.getLogger(__name__)


_FALLBACK_PROVIDER_LABEL = re.compile(
    r"^(?:(?:fallback_chain|fallback_providers)\[\d+\]|main-agent)\(([^)]+)\)$"
)


def _route_provider_name(provider: Any) -> str:
    """Return the provider inside a fallback display label, without changing route labels elsewhere."""
    value = str(provider or "").strip().lower()
    match = _FALLBACK_PROVIDER_LABEL.match(value)
    return match.group(1).strip() if match else value


def _alias_norm(value: Any) -> str:
    return str(value or "").strip().lower().replace(" ", "-")


def _canonical_builtin_provider(name: str) -> bool:
    """Whether a bare name is a canonical built-in, rather than a named-custom alias."""
    try:
        definition = get_provider(name, allow_network=False)
    except Exception:
        logger.debug("Provider catalog lookup failed for %s", name, exc_info=True)
        return False
    return bool(
        definition is not None
        and _alias_norm(getattr(definition, "id", getattr(definition, "name", ""))) == name
    )


def _normalized_custom_base_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().rstrip("/")


def _custom_provider_model_matches(
    agent_model: str, entry: dict[str, Any], *, warm_identifier: Optional[str] = None
) -> bool:
    agent_model_norm = str(agent_model or "").strip().lower()
    provider_model = str(entry.get("model", "") or "").strip().lower()
    if provider_model.endswith(":warm"):
        # A resolved model is not enough to identify a warm route: an ordinary
        # model can share the same provider and URL. Require the requested warm
        # identifier, or the literal alias when resolution has not happened yet.
        # This guard must precede catalog membership: a warm entry's catalog can
        # also list ordinary models, and those must never inherit its body.
        if warm_identifier is not None:
            return str(warm_identifier).strip().lower() == provider_model
        return agent_model_norm == provider_model
    # Multi-model entries (`providers.<name>.models` mapping / legacy `models:` list):
    # matching ANY catalog entry counts, else a provider whose `model` differs from the
    # session model drops its extra_body (e.g. OpenAI service_tier) → wrong billing tier.
    models = entry.get("models")
    catalog = [str(m).strip().lower() for m in models] if isinstance(models, (dict, list, tuple)) else []
    if catalog and agent_model_norm in catalog:
        return True
    return (not provider_model and not catalog) or provider_model == agent_model_norm


def _custom_provider_extra_body_for_agent(
    *, provider: str, model: str, base_url: str, custom_providers: list[dict[str, Any]],
    warm_identifier: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    provider_norm = _route_provider_name(provider)
    if not provider_norm:
        return None
    anonymous_custom = provider_norm == "custom"
    explicit_custom = provider_norm.startswith("custom:")
    # A bare canonical built-in stays a built-in route. A keyed providers entry
    # may override it, but only that exact key may claim the custom entry;
    # explicit custom:<key> always remains unambiguous.
    bare_builtin = (
        not anonymous_custom and not explicit_custom
        and _canonical_builtin_provider(provider_norm)
    )
    if bare_builtin and not any(
        isinstance(entry, dict) and _alias_norm(entry.get("provider_key")) == provider_norm
        for entry in custom_providers or []
    ):
        return None
    target_url = _normalized_custom_base_url(base_url)
    if not target_url:
        return None

    fallback: Optional[dict[str, Any]] = None
    for entry in custom_providers or []:
        if not isinstance(entry, dict):
            continue
        if bare_builtin and _alias_norm(entry.get("provider_key")) != provider_norm:
            continue
        if not anonymous_custom:
            aliases = {
                _alias_norm(alias)
                for alias in custom_provider_aliases(
                    str(entry.get("name", "") or ""),
                    str(entry.get("provider_key", "") or ""),
                )
            }
            if _alias_norm(provider_norm) not in aliases:
                continue
        if _normalized_custom_base_url(entry.get("base_url")) != target_url:
            continue
        extra_body = entry.get("extra_body")
        if not isinstance(extra_body, dict) or not extra_body:
            continue
        if str(entry.get("model", "") or "").strip():
            if _custom_provider_model_matches(model, entry, warm_identifier=warm_identifier):
                return dict(extra_body)
        elif fallback is None:
            fallback = dict(extra_body)
    return fallback


def _merge_custom_provider_extra_body(agent, custom_providers: list[dict[str, Any]]) -> None:
    extra_body = _custom_provider_extra_body_for_agent(
        provider=agent.provider, model=agent.model, base_url=agent.base_url,
        custom_providers=custom_providers,
        warm_identifier=getattr(agent, "warm_identifier", None),
    )
    if not extra_body:
        return
    overrides = dict(getattr(agent, "request_overrides", {}) or {})
    merged_extra_body = dict(extra_body)
    existing_extra_body = overrides.get("extra_body")
    if isinstance(existing_extra_body, dict):
        merged_extra_body.update(existing_extra_body)
    overrides["extra_body"] = merged_extra_body
    agent.request_overrides = overrides
