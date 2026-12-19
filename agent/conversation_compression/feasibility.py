"""Feasibility probe: whether the summary (aux) model can compress this conversation, and what happens to thresholds when it cannot."""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Optional
logger = logging.getLogger("agent.conversation_compression")
def _emit_feasibility_notice(agent: Any, msg: str) -> None:
    """Store + emit a feasibility verdict once per distinct text: every main-runtime change re-probes, and an
    unchanged verdict must not re-warn on each `/model --once` restore or fallback cycle (#114707)."""
    if getattr(agent, "_last_feasibility_notice", None) == msg:
        return
    agent._last_feasibility_notice = msg
    agent._compression_warning = msg
    agent._emit_warning(msg)


def _lower_threshold_to_aux_context(
    agent: Any, *, aux_model: str, aux_context: int, aux_provider: str, aux_base_url: str
) -> None:
    """Lower the live threshold to the aux model's window and tell the user how to fix config.
    The summariser sends one user prompt (no system/tools), so threshold == aux_context is safe.
    Retention is recalibrated through its selected policy: lean is window-relative;
    only legacy follows the lowered threshold."""
    compressor = agent.context_compressor
    old_threshold = compressor.threshold_tokens
    new_threshold = compressor.threshold_tokens = aux_context
    # Durable ceiling: update_model() recomputes threshold_tokens from the main model on every window
    # correction and re-applies this through _apply_threshold_tokens_cap() (#114707).
    compressor._aux_context_ceiling = aux_context
    summary_target_ratio = getattr(compressor, "summary_target_ratio", None)
    if getattr(compressor, "tail_mode", None) == "lean":
        # Keep the window-relative policy owned by the compressor property.
        compressor._tail_token_budget = None
    elif isinstance(summary_target_ratio, (int, float)):
        compressor.tail_token_budget = int(new_threshold * summary_target_ratio)
    main_ctx = compressor.context_length
    if main_ctx:
        compressor.threshold_percent = new_threshold / main_ctx
    safe_pct = int((aux_context / main_ctx) * 100) if main_ctx else 50
    # Mirror the compressor's threshold math (percent floor, output reservation, 64K floor): a suggestion it
    # would override is silently ignored and this warning reappears every session. External engines: keep it plain.
    # The "lower the threshold" suggestion must survive the built-in trigger recomputation (#67422):
    # _effective_threshold_percent() raises sub-75% values back up for main windows under 512K, and
    # _compute_threshold_tokens() further applies the output-token reservation, the 64K floor, and the
    # degenerate-window guard. Recommending a value those would override is silently ignored and this
    # warning would reappear every session — so mirror the compressor's own math and only offer the option
    # when the recomputed trigger actually fits the auxiliary model's context.
    from agent.context_compressor import ContextCompressor as _CC
    recomputed_threshold = None
    if main_ctx and isinstance(compressor, _CC):
        recomputed_threshold = _CC._compute_threshold_tokens(
            main_ctx, _CC._effective_threshold_percent(main_ctx, safe_pct / 100),
            getattr(compressor, "max_tokens", None),
        )
    threshold_suggestion_viable = recomputed_threshold is None or recomputed_threshold <= aux_context
    # "model (provider)" labels for both sides; empty/"auto" provider falls back to the client's base_url hostname.
    _main_model = getattr(agent, "model", "") or "?"
    _main_provider = getattr(agent, "provider", "") or ""
    _aux_provider_label = aux_provider if aux_provider and aux_provider != "auto" else ""
    if not _aux_provider_label:
        try:
            from urllib.parse import urlparse
            _aux_provider_label = urlparse(aux_base_url).hostname or aux_base_url
        except Exception:
            _aux_provider_label = aux_base_url or "auto"
    _main_label = f"{_main_model} ({_main_provider})" if _main_provider else _main_model
    _aux_label = f"{aux_model} ({_aux_provider_label})"
    msg = (
        f"⚠ Compression model {_aux_label} context is {aux_context:,} tokens, but the main model "
        f"{_main_label}'s compression threshold was {old_threshold:,} tokens. "
        f"Auto-lowered this session's threshold to {new_threshold:,} tokens so compression can run.\n"
    )
    if threshold_suggestion_viable:
        msg += (
            f"  To make this permanent, edit config.yaml — either:\n  1. Use a larger compression model:\n"
            f"       auxiliary:\n         compression:\n           model: <model-with-{old_threshold:,}+-context>\n"
            f"  2. Lower the compression threshold:\n       compression:\n         threshold: 0.{safe_pct:02d}"
        )
    else:
        msg += (
            f"  To make this permanent, use a larger compression model in config.yaml:\n       auxiliary:\n"
            f"         compression:\n           model: <model-with-{old_threshold:,}+-context>\n"
            f"  (Lowering compression.threshold cannot help here — with {_main_label}'s {main_ctx:,}-token window, "
            f"Hermes's small-context floor and output reservation would recompute the trigger to "
            f"{recomputed_threshold:,} tokens, still above the compression model's {aux_context:,}.)"
        )
    _emit_feasibility_notice(agent, msg)
    logger.warning(
        "Auxiliary compression model %s has %d token context, below the main model's compression threshold of %d "
        "tokens — auto-lowered session threshold to %d to keep compression working.", aux_model, aux_context,
        old_threshold, new_threshold,
    )


def _aux_inherits_main_route(agent: Any, aux_model: str, aux_base_url: str) -> bool:
    """True when the auxiliary compression client is the main model on the main endpoint."""
    from hermes_cli.route_identity import normalize_route_base_url
    if str(aux_model or "").strip().lower() != str(getattr(agent, "model", "") or "").strip().lower():
        return False
    main_base = normalize_route_base_url(str(getattr(agent, "base_url", "") or ""))
    return not main_base or normalize_route_base_url(aux_base_url) == main_base


def _configured_compression_context_length(agent: Any) -> Optional[int]:
    """``auxiliary.compression.context_length`` as configured now (a session's side tasks follow its
    profile, so the value captured at agent start can belong to an earlier summariser)."""
    try:
        from agent.auxiliary_task_config import _get_auxiliary_task_config
        raw = _get_auxiliary_task_config("compression").get("context_length")
    except Exception:
        logger.debug("Compression context_length unreadable; using the value from agent start", exc_info=True)
        return getattr(agent, "_aux_compression_context_length_config", None)
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _configured_custom_providers(agent: Any) -> Optional[list]:
    """The provider entries as configured now, for measuring the compression model (a side task reads
    them from config.yaml); the list captured at agent start inside a bypass session (its side tasks
    never read the profile) or when config cannot be read."""
    from agent.auxiliary_task_config import _SESSION_AUXILIARY
    if _SESSION_AUXILIARY.get() is not None:
        return getattr(agent, "_custom_providers", None)
    try:
        from hermes_cli.config import get_compatible_custom_providers, load_config_readonly
        return get_compatible_custom_providers(load_config_readonly())
    except Exception:
        logger.debug("Provider entries unreadable; using the ones from agent start", exc_info=True)
        return getattr(agent, "_custom_providers", None)


def check_compression_model_feasibility(agent: Any) -> None:
    """Warn at session start if the aux compression context is below the threshold.
    Called from ``AIAgent.__init__`` (CLI sees it via ``_vprint``); the gateway wires ``status_callback``
    later, so ``replay_compression_warning`` resends it."""
    import agent.conversation_compression as _pkg
    if not agent.compression_enabled:
        return
    try:
        from agent.auxiliary_client import (
            _resolve_task_provider_model, _try_configured_fallback_for_unavailable_client,
            get_text_auxiliary_client,
        )
        from agent.model_metadata import MINIMUM_CONTEXT_LENGTH, get_model_context_length
        # Provider may be "auto"; fall back to the client's base_url hostname so the
        # user can tell where the compression model is actually called.
        try:
            _aux_cfg_provider, _, _, _, _ = _resolve_task_provider_model("compression")
        except Exception:
            _aux_cfg_provider = ""
        client, aux_model = get_text_auxiliary_client("compression", main_runtime=agent._current_main_runtime())
        if client is None or not aux_model:
            fb_client, fb_model, fb_label = _try_configured_fallback_for_unavailable_client(
                "compression", _aux_cfg_provider
            )
            if fb_client is not None and fb_model:
                client, aux_model = fb_client, fb_model
                if "(" in fb_label and fb_label.endswith(")"):
                    _aux_cfg_provider = fb_label.rsplit("(", 1)[1][:-1]
        if client is None or not aux_model:
            if _aux_cfg_provider and _aux_cfg_provider != "auto":
                msg = (
                    f"⚠ Configured auxiliary compression provider '{_aux_cfg_provider}' is unavailable, "
                    "so older messages in long chats will be cut without a summary. Sign in to that "
                    "provider again, or change auxiliary.compression in your config."
                )
            else:
                msg = (
                    "⚠ No auxiliary LLM provider configured: Hermes has no helper model for summarising "
                    "long chats, so older messages will be cut without a summary. Run `hermes setup` to add one."
                )
            _emit_feasibility_notice(agent, msg)
            logger.warning("No auxiliary LLM provider for compression — summaries will be unavailable.")
            return
        aux_base_url = str(getattr(client, "base_url", ""))
        # client.api_key may be a callable (Entra bearer); the resolver only needs a key
        # for live catalogue probes, so pass "" rather than mint a JWT for a lookup.
        _raw_aux_key = getattr(client, "api_key", "")
        aux_api_key = "" if (callable(_raw_aux_key) and not isinstance(_raw_aux_key, str)) else str(_raw_aux_key or "")
        # Resolve each model with its own provider so provider-specific paths (Bedrock table, OpenRouter API)
        # hit the correct client, not the main model's.
        _aux_provider = (
            _aux_cfg_provider if _aux_cfg_provider and _aux_cfg_provider != "auto" else getattr(agent, "provider", "")
        )
        _aux_cfg_ctx = _configured_compression_context_length(agent)
        if _aux_cfg_ctx is None and _aux_inherits_main_route(agent, aux_model, aux_base_url):
            # Same model on the same route: reuse the main model's already-resolved window (which honours
            # model.context_length / provider pins). Re-resolving from scratch lost the pin and auto-lowered
            # the session threshold to a catch-all catalog value (#89500, #45519).
            aux_context = int(agent.context_compressor.context_length)
        else:
            aux_context = get_model_context_length(
                aux_model, base_url=aux_base_url, api_key=aux_api_key, config_context_length=_aux_cfg_ctx,
                provider=_aux_provider, custom_providers=_configured_custom_providers(agent),
            )
        # Aux model must meet MINIMUM_CONTEXT_LENGTH like the main model, else it cannot summarise a full window.
        if aux_context and aux_context < MINIMUM_CONTEXT_LENGTH:
            raise ValueError(
                f"Auxiliary compression model {aux_model} has a context "
                f"window of {aux_context:,} tokens, which is below the "
                f"minimum {MINIMUM_CONTEXT_LENGTH:,} required by Hermes "
                f"Agent.  Choose a compression model with at least "
                f"{MINIMUM_CONTEXT_LENGTH // 1000}K context (set "
                f"auxiliary.compression.model in config.yaml), or set "
                f"auxiliary.compression.context_length to override the "
                f"detected value if it is wrong."
            )
        if aux_context < agent.context_compressor.threshold_tokens:
            _pkg._lower_threshold_to_aux_context(
                agent, aux_model=aux_model, aux_context=aux_context, aux_provider=_aux_cfg_provider,
                aux_base_url=aux_base_url,
            )
        elif getattr(agent, "_last_feasibility_notice", None) is not None:
            # Symmetric un-clamp: the summariser fits again, so the stale "auto-lowered" notice must not be
            # replayed (``replay_compression_warning``) for a session that is no longer clamped (#114707).
            agent._last_feasibility_notice = None
            agent._compression_warning = None
    except ValueError:
        # Hard rejections (aux below minimum context) must propagate so the session refuses to start.
        raise
    except Exception as exc:
        logger.debug("Compression feasibility check failed (non-fatal): %s", exc)


def replay_compression_warning(agent: Any) -> None:
    """Re-send the stored compression warning through ``status_callback``.
    Called once at the start of the first ``run_conversation()``, when the gateway callback (absent during
    ``__init__``) is finally wired."""
    msg = getattr(agent, "_compression_warning", None)
    if msg and agent.status_callback:
        # Replayed as a classified diagnostic so every sink applies its own policy snapshot.
        from gateway.warning_notifications import DiagnosticText
        with contextlib.suppress(Exception):
            agent.status_callback("lifecycle", DiagnosticText(msg))
