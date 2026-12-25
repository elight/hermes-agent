"""Resolve ``<box>:warm`` names against gpud's durable warm seat."""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Optional

_WARM_BOXES = frozenset({"llmbox", "gozer", "cachyos"})
_WARM_STATES = frozenset({"ready", "swap", "start"})
_WARM_TIMEOUT_SECONDS = 5.0


class WarmResolutionError(ValueError):
    """A warm identifier or its provider configuration is invalid."""


class WarmUnavailableError(WarmResolutionError):
    """A warm box cannot currently serve its durable warm model."""


@dataclass(frozen=True)
class WarmRoute:
    box: str
    provider: str
    model: str
    base_url: str
    warm_url: str


def _warm_box(value: Any) -> Optional[str]:
    raw = str(value or "").strip()
    if not raw.endswith(":warm"):
        return None
    box = raw[:-len(":warm")].strip().lower()
    if box not in _WARM_BOXES:
        raise WarmResolutionError(
            f"unknown warm box {box or raw!r}; expected one of {sorted(_WARM_BOXES)}"
        )
    return box


def _known_warm_box(value: Any) -> Optional[str]:
    """Return a supported warm box, or None for ordinary/unknown names.

    Unknown names are rejected by ``_warm_box`` when the fallback walker actually
    uses them; an unused bad backup must not prevent an ordinary primary from
    starting.
    """
    raw = str(value or "").strip()
    if not raw.endswith(":warm"):
        return None
    box = raw[:-len(":warm")].strip().lower()
    return box if box in _WARM_BOXES else None


def _default_provider_lookup(box: str) -> tuple[str, dict[str, Any]]:
    from hermes_cli.runtime_provider_custom import _get_named_custom_provider

    candidates = {
        "llmbox": ("custom:gpud", "gpud", "custom:llmbox", "llmbox"),
        "cachyos": ("custom:gpud-cachyos", "gpud-cachyos", "custom:cachyos", "cachyos"),
        "gozer": ("custom:gozer", "gozer"),
    }[box]
    for candidate in candidates:
        entry = _get_named_custom_provider(candidate, resolve_credentials=False)
        if entry and str(entry.get("base_url") or entry.get("api") or entry.get("url") or "").strip():
            return candidate, entry
    raise WarmResolutionError(
        f"no configured provider for warm box {box!r}; add its gpud providers: entry"
    )


def _warm_url(base_url: str) -> str:
    root = base_url.rstrip("/").removesuffix("/v1")
    return root + "/gpu/warm"


def _read_warm_payload(warm_url: str, opener: Callable) -> dict[str, Any]:
    request = urllib.request.Request(warm_url, headers={"Accept": "application/json"})
    try:
        with opener(request, timeout=_WARM_TIMEOUT_SECONDS) as response:
            status = getattr(response, "status", 200)
            if status != 200:
                raise WarmUnavailableError(f"gpud warm endpoint returned HTTP {status}: {warm_url}")
            payload = json.load(response)
    except WarmUnavailableError:
        raise
    except (urllib.error.URLError, http.client.HTTPException, OSError,
            json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise WarmUnavailableError(f"gpud warm endpoint is unavailable: {warm_url}: {exc}") from exc
    if not isinstance(payload, dict):
        raise WarmUnavailableError(f"gpud warm endpoint returned a non-object: {warm_url}")
    return payload


def resolve_warm_route(
    identifier: Any,
    *,
    provider_lookup: Optional[Callable[[str], tuple[str, dict[str, Any]] | None]] = None,
    opener: Optional[Callable] = None,
) -> Optional[WarmRoute]:
    """Resolve one warm identifier, or return None for an ordinary model id."""
    box = _warm_box(identifier)
    if box is None:
        return None
    lookup = provider_lookup or _default_provider_lookup
    found = lookup(box)
    if not found:
        raise WarmResolutionError(f"no provider found for warm box {box!r}")
    provider, entry = found
    base_url = str(entry.get("base_url") or entry.get("api") or entry.get("url") or "").strip()
    if not base_url:
        raise WarmResolutionError(f"provider {provider!r} for {box!r} has no base_url")
    warm_url = _warm_url(base_url)
    payload = _read_warm_payload(warm_url, opener or urllib.request.urlopen)
    model = str(payload.get("warm_model") or "").strip()
    warm = payload.get("warm")
    if not model:
        raise WarmUnavailableError(f"gpud warm endpoint named no warm_model: {warm_url}")
    if not isinstance(warm, dict) or warm.get("model") != model or warm.get("state") not in _WARM_STATES:
        raise WarmUnavailableError(f"gpud warm model is not ready: {warm_url}")
    return WarmRoute(box=box, provider=provider, model=model, base_url=base_url, warm_url=warm_url)


def resolve_warm_route_with_fallback(
    identifier: Any,
    *,
    fallback_entries: Optional[list[dict[str, Any]]] = None,
    provider_lookup: Optional[Callable[[str], tuple[str, dict[str, Any]] | None]] = None,
    opener: Optional[Callable] = None,
) -> Optional[WarmRoute]:
    """Resolve a warm primary, then only warm fallbacks when that box is down."""
    if _warm_box(identifier) is None:
        return None
    if fallback_entries is None:
        from hermes_cli.config import load_config_readonly
        from hermes_cli.fallback_config import get_fallback_chain

        fallback_entries = get_fallback_chain(load_config_readonly())
    last_unavailable: Optional[WarmUnavailableError] = None
    for entry in [{"model": identifier}, *(fallback_entries or [])]:
        model = entry.get("model") if isinstance(entry, dict) else None
        if not isinstance(model, str) or not model.strip():
            continue
        try:
            route = resolve_warm_route(model, provider_lookup=provider_lookup, opener=opener)
        except WarmUnavailableError as exc:
            last_unavailable = exc
            continue
        if route is not None:
            return route
    if last_unavailable is not None:
        raise last_unavailable
    return None


def _default_runtime_resolver(**kwargs):
    from hermes_cli.runtime_provider import resolve_runtime_provider

    return resolve_runtime_provider(**kwargs)


def _call_warm_resolver(resolver: Callable, identifier: Any, fallback_entries):
    """Use an explicit chain only with the built-in chain resolver.

    Custom resolvers remain identifier-only seams: they own their fallback
    semantics and must not suddenly receive a new keyword argument.
    """
    if fallback_entries is not None and resolver is resolve_warm_route_with_fallback:
        return resolver(identifier, fallback_entries=fallback_entries)
    return resolver(identifier)


def _provider_matches_route(provider: Any, route: WarmRoute) -> bool:
    if not provider:
        return True
    value = str(provider).strip().lower()
    if value in {"auto", "custom"}:
        return True
    target = str(route.provider).strip().lower()
    return value == target or value.removeprefix("custom:") == target.removeprefix("custom:")


def _provider_names_box(provider: Any, box: str) -> bool:
    if not provider or not box:
        return False
    value = str(provider).strip().lower().removeprefix("custom:")
    if value == box or value.endswith("-" + box) or value.endswith("_" + box) or value.startswith(box + "-") or value.startswith(box + "_"):
        return True
    # A fallback can select a different box.  The explicit provider on the
    # original warm identifier still has to be validated against that box's
    # own configured provider, not against the provider name's spelling.
    try:
        configured_provider, _entry = _default_provider_lookup(box)
    except WarmResolutionError:
        return False
    return value == str(configured_provider).strip().lower().removeprefix("custom:")


def warm_explicit_api_key(requested, explicit_base_url, explicit_api_key, route: WarmRoute):
    if not explicit_api_key:
        return None
    requested_norm = str(requested or "").strip().lower().removeprefix("custom:")
    route_norm = str(route.provider).strip().lower().removeprefix("custom:")
    if requested_norm and requested_norm == route_norm:
        return explicit_api_key
    if explicit_base_url and explicit_base_url.rstrip("/") == route.base_url.rstrip("/"):
        return explicit_api_key
    return None


def _route_key(route: WarmRoute) -> tuple[str, str, str, str]:
    return (route.box, str(route.provider).lower(), route.model, route.base_url.rstrip("/"))


def _resolve_warm_fallback_model(
    fallback_model,
    *,
    resolve_route: Callable,
    resolve_runtime: Callable,
    selected_route: Optional[WarmRoute] = None,
):
    if not fallback_model:
        return fallback_model
    entries = fallback_model if isinstance(fallback_model, list) else [fallback_model]
    resolved_entries = []
    seen_keys = {_route_key(selected_route)} if selected_route is not None else set()
    # The primary may search the global warm chain when its own box is down.
    # A fallback list entry is one route: with the default primary resolver,
    # use the own-box resolver instead. Custom resolvers remain explicit seams.
    entry_resolver = (
        resolve_warm_route
        if resolve_route is resolve_warm_route_with_fallback
        else resolve_route
    )
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model = entry.get("model")
        if not isinstance(model, str) or not model.strip():
            continue
        if _warm_box(model) is None:
            # Ordinary entries are explicit user choices, not silent substitutions:
            # keep them unchanged and in their original order.
            resolved_entries.append(entry)
            continue
        # A fallback entry denotes one box, not a request to search the
        # global warm chain. A down box is dropped here so the next
        # user-listed entry keeps its original position.
        try:
            route = entry_resolver(model)
            if route is None or _route_key(route) in seen_keys:
                continue
            runtime = resolve_runtime(
                requested=route.provider,
                target_model=route.model,
                explicit_base_url=route.base_url,
            )
        except WarmUnavailableError:
            continue
        except WarmResolutionError:
            # A known box with broken provider configuration is an unavailable
            # fallback; an unknown identifier still fails loudly when used.
            if _known_warm_box(model) is None:
                raise
            continue
        seen_keys.add(_route_key(route))
        resolved_entry = dict(entry)
        resolved_entry.update({
            "provider": runtime.get("provider") or route.provider,
            "requested_provider": route.provider,
            "model": route.model,
            "base_url": runtime.get("base_url") or route.base_url,
            "api_key": runtime.get("api_key"),
            "api_mode": runtime.get("api_mode") or entry.get("api_mode"),
            "credential_pool": runtime.get("credential_pool"),
            "request_overrides": runtime.get("request_overrides"),
        })
        resolved_entries.append(resolved_entry)
    return resolved_entries


def resolve_warm_agent_init(
    init_kwargs: dict[str, Any],
    *,
    route_resolver: Optional[Callable] = None,
    runtime_resolver: Optional[Callable] = None,
) -> dict[str, Any]:
    """Replace warm constructor values with the currently serving route."""
    resolve_route = route_resolver or resolve_warm_route_with_fallback
    resolve_runtime = runtime_resolver or _default_runtime_resolver
    fallback_model = init_kwargs.get("fallback_model")
    if isinstance(fallback_model, list):
        fallback_entries = fallback_model
    elif isinstance(fallback_model, dict):
        fallback_entries = [fallback_model]
    else:
        fallback_entries = None
    route = _call_warm_resolver(resolve_route, init_kwargs.get("model"), fallback_entries)
    if route is None:
        if _warm_box(init_kwargs.get("model")) is not None:
            raise WarmUnavailableError(
                f"warm model {init_kwargs.get('model')!r} is unavailable"
            )
        resolved = dict(init_kwargs)
        if fallback_model:
            entries = fallback_model if isinstance(fallback_model, list) else [fallback_model]
            warm_entries = [
                entry for entry in entries
                if isinstance(entry, dict)
                and str(entry.get("model") or "").strip().endswith(":warm")
            ]
            if warm_entries and all(
                _known_warm_box(entry.get("model")) is not None for entry in warm_entries
            ):
                resolved["fallback_model"] = _resolve_warm_fallback_model(
                    fallback_model,
                    resolve_route=resolve_route,
                    resolve_runtime=resolve_runtime,
                )
        return resolved
    original_box = _warm_box(init_kwargs.get("model"))
    for key in ("provider", "requested_provider"):
        if not _provider_matches_route(init_kwargs.get(key), route) and not _provider_names_box(
            init_kwargs.get(key), original_box or ""
        ):
            raise WarmResolutionError(
                f"explicit provider {init_kwargs.get(key)!r} does not match warm box {route.box!r}"
            )
    runtime = resolve_runtime(
        requested=route.provider,
        target_model=route.model,
        explicit_base_url=route.base_url,
    )
    resolved = dict(init_kwargs)
    resolved.update({
        "model": route.model,
        "provider": runtime.get("provider") or route.provider,
        "requested_provider": route.provider,
        "base_url": runtime.get("base_url") or route.base_url,
        "api_key": runtime.get("api_key"),
        "api_mode": runtime.get("api_mode"),
        "command": runtime.get("command"),
        "args": list(runtime.get("args") or []),
        "credential_pool": runtime.get("credential_pool"),
        "request_overrides": init_kwargs.get("request_overrides") or runtime.get("request_overrides"),
        "capabilities": runtime.get("capabilities"),
    })
    if "fallback_model" in init_kwargs:
        resolved["fallback_model"] = _resolve_warm_fallback_model(
            init_kwargs.get("fallback_model"),
            resolve_route=resolve_route,
            resolve_runtime=resolve_runtime,
            selected_route=route,
        )
    return resolved


def _aux_route_tuple(resolved: dict[str, Any]) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    return (
        resolved.get("requested_provider") or resolved.get("provider"),
        resolved.get("model"),
        resolved.get("base_url"),
        resolved.get("api_key"),
        resolved.get("api_mode"),
    )


def _ordinary_aux_entry_tuple(entry: dict[str, Any]) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Keep an explicitly configured ordinary fallback exactly as written."""
    from hermes_cli.fallback_config import resolve_entry_api_key

    return (
        entry.get("provider"),
        entry.get("model"),
        entry.get("base_url"),
        resolve_entry_api_key(entry),
        entry.get("api_mode"),
    )


def warm_aux_fallback_entries(
    model: Any,
    task_config: dict[str, Any],
    *,
    default_model_resolver: Optional[Callable] = None,
) -> Optional[list[dict[str, Any]]]:
    """Collect auxiliary chains, optionally filling only registered provider defaults."""
    if _warm_box(model) is None:
        return None
    from hermes_cli.config import load_config_readonly
    from hermes_cli.fallback_config import get_fallback_chain

    entries = [
        *(task_config.get("fallback_chain") or []),
        *get_fallback_chain(load_config_readonly()),
    ]
    if default_model_resolver is not None:
        normalized = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if not str(entry.get("model") or "").strip() and entry.get("provider"):
                default = default_model_resolver(str(entry["provider"]).strip())
                if default:
                    entry = {**entry, "model": default}
            normalized.append(entry)
        entries = normalized
    return entries or None


def resolve_warm_aux_route(
    provider: Optional[str],
    model: Optional[str],
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    api_mode: Optional[str] = None,
    *,
    route_resolver: Optional[Callable] = None,
    runtime_resolver: Optional[Callable] = None,
    fallback_entries: Optional[list[dict[str, Any]]] = None,
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Resolve a warm auxiliary route into the existing provider/model tuple.

    When an auxiliary task supplies its own fallback list, walk the primary and then those entries
    in order.  Each warm entry is resolved only against its own box; an ordinary entry is kept
    verbatim.  The main agent's startup resolver does not use this path and still never substitutes
    a paid provider on its own.
    """
    if fallback_entries is None:
        resolved = resolve_warm_agent_init(
            {
                "model": model,
                "provider": provider,
                "base_url": base_url,
                "api_key": api_key,
                "api_mode": api_mode,
            },
            route_resolver=route_resolver,
            runtime_resolver=runtime_resolver,
        )
        return _aux_route_tuple(resolved)

    entries = [
        {
            "provider": provider,
            "model": model,
            "base_url": base_url,
            "api_key": api_key,
            "api_mode": api_mode,
        },
        *fallback_entries,
    ]
    last_unavailable = None
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        entry_model = entry.get("model")
        if not isinstance(entry_model, str) or not entry_model.strip():
            continue
        if index and _warm_box(entry_model) is None:
            # This fallback was explicitly written by the user.  Preserve it instead of routing it
            # through the primary box or inventing a provider for it.
            if not entry.get("provider"):
                continue
            return _ordinary_aux_entry_tuple(entry)
        try:
            resolved = resolve_warm_agent_init(
                {**entry, "model": entry_model},
                route_resolver=route_resolver or resolve_warm_route,
                runtime_resolver=runtime_resolver,
            )
        except WarmUnavailableError as exc:
            last_unavailable = exc
            continue
        return _aux_route_tuple(resolved)
    if last_unavailable is not None:
        raise last_unavailable
    raise WarmUnavailableError(f"warm model {model!r} is unavailable and no configured fallback is ready")


def resolve_hindsight_config(
    config: dict[str, Any],
    *,
    route_resolver: Optional[Callable] = None,
) -> dict[str, Any]:
    """Materialize warm Hindsight routes without discarding ordinary failover entries.

    The Hindsight daemon owns the eventual request path; this helper is the config-materialization
    seam for a caller that does own it.  Warm entries always resolve against their own box.  Ordinary
    entries remain in the chain, and a warm primary may use an explicitly listed ordinary member
    when its box is down.
    """
    resolve = route_resolver or resolve_warm_route
    members = [dict(member) for member in (config.get("llm_members") or []) if isinstance(member, dict)]
    resolved = dict(config)
    primary_model = config.get("llm_model")
    primary_route = None
    primary_error = None
    primary_fallback_selected = False

    if _warm_box(primary_model) is not None:
        try:
            primary_route = resolve(primary_model)
        except WarmUnavailableError as exc:
            primary_error = exc
        if primary_route is None:
            # A resolver can report an unavailable warm seat by returning None
            # instead of raising.  Try the explicit member chain in either case.
            for member in members:
                member_model = member.get("model")
                if _warm_box(member_model) is None:
                    # Select the backup as one complete route.  Keeping the
                    # primary's provider or key would send the backup's model
                    # to the wrong endpoint with the wrong credential.
                    resolved["llm_provider"] = member.get("provider") or ""
                    resolved["llm_model"] = member_model
                    resolved["llm_base_url"] = member.get("base_url")
                    resolved["llm_api_key"] = member.get("api_key") or ""
                    primary_fallback_selected = True
                    primary_error = None
                    break
                try:
                    member_route = resolve(member_model)
                except WarmUnavailableError as exc:
                    primary_error = exc
                    continue
                if member_route is None:
                    primary_error = WarmUnavailableError(
                        f"warm model {member_model!r} is unavailable"
                    )
                    continue
                primary_route = member_route
                # A warm backup is also a complete route.  The final update below
                # replaces its model and URL; provider and key must come from the
                # same member rather than leak from the unavailable primary.
                resolved["llm_provider"] = member.get("provider") or ""
                resolved["llm_api_key"] = member.get("api_key") or ""
                break
            if primary_route is None and not primary_fallback_selected:
                if primary_error is not None:
                    raise primary_error
                raise WarmUnavailableError(f"warm model {primary_model!r} is unavailable")

    if primary_route is not None:
        resolved["llm_model"] = primary_route.model
        resolved["llm_base_url"] = primary_route.base_url

    resolved_members = []
    for member in members:
        member_model = member.get("model")
        if _warm_box(member_model) is None:
            resolved_members.append(member)
            continue
        try:
            route = resolve(member_model)
        except WarmUnavailableError:
            continue
        if route is None:
            continue
        updated_member = dict(member)
        updated_member["model"] = route.model
        updated_member["base_url"] = route.base_url
        resolved_members.append(updated_member)
    resolved["llm_members"] = resolved_members
    return resolved
