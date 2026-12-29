"""Custom-provider ``extra_body`` matching for agent init and fallback swaps.

Moved out of ``agent/agent_init.py`` (over its 2199-line cap) without changing
behaviour; ``agent_init`` re-exports these names for its existing callers.
"""

from __future__ import annotations

from typing import Any, Optional


def _normalized_custom_base_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().rstrip("/")


def _custom_provider_model_matches(
    agent_model: str, entry: dict[str, Any], *, warm_identifier: Optional[str] = None
) -> bool:
    agent_model_norm = str(agent_model or "").strip().lower()
    # Multi-model entries (`providers.<name>.models` mapping / legacy `models:` list):
    # matching ANY catalog entry counts, else a provider whose `model` differs from the
    # session model drops its extra_body (e.g. OpenAI service_tier) → wrong billing tier.
    models = entry.get("models")
    catalog = [str(m).strip().lower() for m in models] if isinstance(models, (dict, list, tuple)) else []
    if catalog and agent_model_norm in catalog:
        return True
    provider_model = str(entry.get("model", "") or "").strip().lower()
    if provider_model.endswith(":warm"):
        # A resolved model is not enough to identify a warm route: an ordinary
        # model can share the same provider and URL. Require the requested warm
        # identifier, or the literal alias when resolution has not happened yet.
        if warm_identifier is not None:
            return str(warm_identifier).strip().lower() == provider_model
        return agent_model_norm == provider_model
    return (not provider_model and not catalog) or provider_model == agent_model_norm


def _custom_provider_extra_body_for_agent(
    *, provider: str, model: str, base_url: str, custom_providers: list[dict[str, Any]],
    warm_identifier: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    provider_norm = (provider or "").strip().lower()
    if provider_norm != "custom" and not provider_norm.startswith("custom:"):
        return None
    provider_key_filter = provider_norm.partition(":")[2].strip()
    target_url = _normalized_custom_base_url(base_url)
    if not target_url:
        return None

    fallback: Optional[dict[str, Any]] = None
    for entry in custom_providers or []:
        if not isinstance(entry, dict):
            continue
        entry_keys = {
            str(entry.get("provider_key", "") or "").strip().lower(),
            str(entry.get("name", "") or "").strip().lower(),
        }
        if provider_key_filter and provider_key_filter not in entry_keys:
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
