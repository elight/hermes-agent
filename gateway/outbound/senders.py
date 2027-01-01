"""Standalone per-platform senders and error helpers for send_message."""

from pm import install_hint
import contextlib
import inspect
import logging
import os
import re

from agent.redact import redact_sensitive_text

logger = logging.getLogger("tools.send_message_tool")

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"}
_AUDIO_EXTS = {".ogg", ".opus", ".mp3", ".m2a", ".wav", ".m4a", ".flac"}
_VOICE_EXTS = {".ogg", ".opus"}
# Captionable on the media bubble; voice/audio notes excluded (a caption there reads as a separate label).
_CAPTIONABLE_EXTS = _IMAGE_EXTS | _VIDEO_EXTS | {".pdf", ".doc", ".docx", ".txt", ".md", ".csv", ".xlsx", ".zip"}
# Native caption limit (chars): one conservative shared ceiling (Telegram's 1024 lives in its plugin).
_DEFAULT_CAPTION_LIMIT = 4096


def _media_caption_split(text, media_files, *, max_caption_len):
    """Single chokepoint deciding whether text rides on the media bubble as its caption:
    ``(caption, "")`` only for exactly one captionable file (not a voice/audio note) whose
    text fits ``max_caption_len``, else ``(None, text)`` — multi-file caption→file association
    is ambiguous. Length is codepoints. The Telegram plugin's standalone sender keeps its own copy
    (it re-checks the *formatted* caption in UTF-16 units, since escaping inflates it)."""
    stripped = (text or "").strip()
    media = media_files or []
    if (not stripped or len(media) != 1 or len(stripped) > max_caption_len or media[0][1]
            or os.path.splitext(media[0][0])[1].lower() not in _CAPTIONABLE_EXTS):
        return None, text
    return stripped, ""


_URL_SECRET_QUERY_RE = re.compile(
    r"([?&](?:access_token|api[_-]?key|auth[_-]?token|token|signature|sig)=)([^&#\s]+)", re.IGNORECASE)
_GENERIC_SECRET_ASSIGN_RE = re.compile(
    r"\b(access_token|api[_-]?key|auth[_-]?token|signature|sig)\s*=\s*([^\s,;]+)", re.IGNORECASE)


def _sanitize_error_text(text) -> str:
    """Redact secrets from error text before surfacing it to users/models."""
    redacted = _URL_SECRET_QUERY_RE.sub(lambda m: f"{m.group(1)}***", redact_sensitive_text(text))
    return _GENERIC_SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}=***", redacted)


def _error(message: str) -> dict:
    """Build a standardized error payload with redacted content."""
    return {"error": _sanitize_error_text(message)}


def _success(platform: str, chat_id, warnings=None, **fields) -> dict:
    """Standard success payload; ``warnings`` is only included when non-empty."""
    return {"success": True, "platform": platform, "chat_id": chat_id, **fields,
            **({"warnings": warnings} if warnings else {})}


_NO_DELIVERABLE = "No deliverable text or media remained after processing MEDIA tags"


def _adapter_media_method(ext, voice, force_document=False):
    """``(adapter method, kind)``: document when forced, else image / video / voice by
    extension (``voice`` already folds in the caller's audio rule)."""
    if force_document:
        return "send_document", "document"
    if ext in _IMAGE_EXTS:
        return "send_image_file", "image"
    if ext in _VIDEO_EXTS:
        return "send_video", "video"
    return ("send_voice", "audio") if voice else ("send_document", "document")


class SharedBotTargetRefused(PermissionError):
    """``_live_adapter`` refused a shared-bot satellite a target no route maps to it. Raised, not
    ``None``: ``None`` means "no live adapter" and sends the caller to a standalone fallback.
    A ``PermissionError`` so bundled platform plugins catch it by the builtin type without
    importing a core name outside the published plugin API."""


def _live_adapter(platform, chat_id=None, thread_id=None, *, lookup_failed_warning=None):
    """``(runner, adapter)`` for the in-process gateway; ``(None, None)`` standalone (cron);
    ``(runner, None)`` when the lookup fails — logged when a warning is given, never silently
    swallowed (a silent fall-through could recreate a reconnect storm).

    Multiplex: the adapter is the ACTIVE PROFILE's (``_profile_adapters[profile]``), never a bare
    ``runner.adapters`` hit — that map holds the default profile's bots, so a secondary profile's turn
    would post/react with the default bot's identity. A profile with no adapter for the platform
    yields ``None`` (fail closed → the caller's scoped standalone sender or an error), never the
    default bot. Same resolver shape as ``hermes_cli/platform_actions.py::_resolve_adapter``.

    A shared-bot satellite's map borrows the primary's bots unscoped, so the borrowed bot is only
    handed out for a (*chat_id*, *thread_id*) a default-bot route maps to that profile
    (``_shared_bot_target_allowed``, #147602); every caller here picks its own target."""
    try:
        from gateway.run import _gateway_runner_ref
        runner = _gateway_runner_ref()
    except Exception:
        runner = None
    if runner is None:
        return None, None
    try:
        resolve = getattr(runner, "_authorization_adapter", None)
        if not callable(resolve):  # bare runner stubs without the authz mixin
            return runner, runner.adapters.get(platform)
        from hermes_cli.profiles import get_active_profile_name
        profile = get_active_profile_name()
        adapter = resolve(platform, profile)
        allowed = adapter is None or runner._shared_bot_target_allowed(platform, profile, chat_id, thread_id)
    except Exception:
        if lookup_failed_warning:
            logger.warning(lookup_failed_warning, exc_info=True)
        return runner, None
    if not allowed:
        where = f"{getattr(platform, 'value', platform)}:{chat_id}" + (f" thread {thread_id}" if thread_id else "")
        raise SharedBotTargetRefused(
            f"Profile '{profile}' shares the default profile's bot and no gateway.profile_routes entry routes "
            f"{where} to it; refusing to send through the shared bot.")
    return runner, adapter


def _plugin_standalone_sender(platform_name, *, label=None, discover=True):
    """``(standalone_sender_fn, None)`` for a registered plugin or ``(None, error_dict)``;
    ``discover`` runs the idempotent plugin scan first."""
    from gateway.platform_registry import platform_registry
    if discover:
        from hermes_cli.plugins import discover_plugins
        discover_plugins()
    entry = platform_registry.get(platform_name)
    if entry is None or entry.standalone_sender_fn is None:
        return None, {"error": f"{label or platform_name} plugin not registered or missing standalone_sender_fn"}
    return entry.standalone_sender_fn, None


def _accepts_kwarg(fn, name):
    """True when ``fn`` takes keyword ``name`` (named or through ``**kwargs``); an uninspectable
    callable is assumed to (the documented contract). Uncached: a plugin's sender may be an
    unhashable callable object, and one signature read per send is cheap."""
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(p.kind is p.VAR_KEYWORD or (p.name == name and p.kind is not p.POSITIONAL_ONLY) for p in params)


def _optional_sender_kwargs(sender, **kwargs):
    """``kwargs`` minus the optional ones ``sender`` does not take: a ``standalone_sender_fn``
    written to the earlier contract (no ``notify``) keeps working. ``None`` values are dropped too."""
    return {k: v for k, v in kwargs.items() if v is not None and _accepts_kwarg(sender, k)}


async def _registry_standalone_send(platform_name, pconfig, chat_id, message, thread_id=None):
    """One-shot text send through a plugin's ``standalone_sender_fn``."""
    sender, err = _plugin_standalone_sender(platform_name)
    return err or await sender(pconfig, chat_id, message, thread_id=thread_id)


async def _resolve_slack_user_target(token, chat_id):
    """Resolve ``user:U...`` / ``user_name:<handle>`` to a D... DM conversation (chat.postMessage
    needs a conversation ID); ``user_name:`` goes through users.list first (stable handle match
    only); other ids pass through. ``(chat_id, None)`` or ``(None, error_dict)``."""
    if not (chat_id.startswith("user:") or chat_id.startswith("user_name:")):
        return chat_id, None
    try:
        import aiohttp
    except ImportError:
        return None, {"error": "aiohttp not installed. Run: "
                      f"{install_hint('messaging')}"}
    from gateway.platforms.base import describe_proxy_error, resolve_proxy_url, proxy_kwargs_for_aiohttp
    proxy = resolve_proxy_url()
    try:
        _sess_kw, _req_kw = proxy_kwargs_for_aiohttp(proxy)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), **_sess_kw) as session:
            async def post_api(method, payload):
                async with session.post(f"https://slack.com/api/{method}", headers=headers, json=payload,
                                        **_req_kw) as resp:
                    return await resp.json()

            if chat_id.startswith("user_name:"):
                name = chat_id[len("user_name:"):]
                query = name.strip().lstrip("@").lower()
                matches, cursor = [], None
                for _page in range(20):
                    data = await post_api("users.list", {"limit": 200, **({"cursor": cursor} if cursor else {})})
                    if not data.get("ok"):
                        return None, _error(f"Slack users.list error: {data.get('error', 'unknown')}")
                    # Stable handle only: display/real names are mutable and non-unique.
                    matches += [m for m in data.get("members", []) if not (m.get("deleted") or m.get("is_bot"))
                                and str(m.get("name", "")).strip().lower() == query]
                    cursor = (data.get("response_metadata") or {}).get("next_cursor")
                    if not cursor:
                        break
                if not matches:
                    return None, _error(f"Could not resolve Slack user '@{name}'.")
                if len(matches) > 1:
                    return None, _error(f"Slack user '@{name}' matched multiple Slack users. Use a Slack user ID instead.")
                chat_id = f"user:{matches[0].get('id')}"
            opened = await post_api("conversations.open", {"users": chat_id[len("user:"):]})
            if not opened.get("ok"):
                return None, _error(f"Slack conversations.open error: {opened.get('error', 'unknown')}. "
                                    "Check bot permissions (im:write).")
            dm_id = (opened.get("channel") or {}).get("id")
            return (dm_id, None) if dm_id else (None, _error("Slack conversations.open did not return a DM channel ID"))
    except Exception as e:
        # aiohttp echoes a malformed proxy URL (password included) as the InvalidURL text.
        return None, _error(f"Slack DM resolution failed: {describe_proxy_error(e, proxy) or e}")


# "ephemeral connect (may re-init E2EE per send, see #46310)",
async def _send_matrix_via_adapter(pconfig, chat_id, message, media_files=None, thread_id=None,
                                   routing_metadata=None, max_message_length=None):
    """Matrix adapter send (native media preserved). Prefer the live gateway adapter's persistent
    olm/megolm session: ephemeral per-send connects re-init E2EE and claim one-time keys, which
    under bursts exhausts recipient OTKs and silently drops messages — ephemeral is cron-only.

    When a live gateway adapter is available (i.e. the tool runs inside a running gateway), the persistent
    connection is reused — one olm/megolm session for all sends. This avoids per-message E2EE re-init storms
    that exhaust recipient OTKs and silently drop messages (issue #46310).
    """
    media_files = media_files or []
    metadata = {**(routing_metadata or {}), **({"thread_id": thread_id} if thread_id else {})} or None
    from gateway.config import Platform
    try:
        _, live_adapter = _live_adapter(Platform.MATRIX, chat_id, thread_id, lookup_failed_warning=(
            "Matrix: live gateway adapter lookup failed; falling back to an "
            "ephemeral connect (may re-init E2EE per send)"))
    except SharedBotTargetRefused as e:
        return _error(str(e))
    if live_adapter is not None:
        # Owned by the gateway — must NOT be disconnected (return before the ephemeral ``finally``).
        return await _matrix_send_core(
            live_adapter, chat_id, message, media_files, metadata, max_message_length,
        )
    try:
        from plugins.platforms.matrix.adapter import MatrixAdapter
    except ImportError:
        return {"error": "Matrix dependencies not installed. Run: "
                f"{install_hint('matrix')}"}
    adapter = MatrixAdapter(pconfig)
    try:
        if not await adapter.connect():
            return _error("Matrix connect failed")
        return await _matrix_send_core(
            adapter, chat_id, message, media_files, metadata, max_message_length,
        )
    except Exception as e:
        return _error(f"Matrix send failed: {e}")
    finally:
        with contextlib.suppress(Exception):
            await adapter.disconnect()


async def _matrix_send_core(adapter, chat_id, message, media_files, metadata, max_message_length=None):
    """Core send logic shared by live and ephemeral Matrix adapters."""
    from gateway.platforms._shared import send_result_delivery_fields

    last_result = None
    result_chat_id = chat_id
    alert_fields = {}

    def remember_destination(result):
        nonlocal result_chat_id, alert_fields
        raw = getattr(result, "raw_response", None)
        destination = raw.get("alert_destination", {}) if isinstance(raw, dict) else {}
        if destination.get("chat_id"):
            result_chat_id = destination["chat_id"]
        for key in ("alert_redirect", "alert_destination", "alert_redirect_state"):
            value = getattr(result, key, None)
            if value is None and isinstance(raw, dict):
                value = raw.get(key)
            if value is not None:
                alert_fields[key] = value

    def failure_response(message, result=None):
        response = _error(message)
        if result is not None:
            response.update(send_result_delivery_fields(result))
        response.update(alert_fields)
        if alert_fields:
            response["chat_id"] = result_chat_id
        return response

    if message.strip():
        last_result = await adapter.send(
            chat_id, message, metadata=metadata, max_message_length=max_message_length,
        )
        remember_destination(last_result)
        if not last_result.success:
            return failure_response(f"Matrix send failed: {last_result.error}", last_result)
    for media_path, is_voice in media_files:
        if not os.path.exists(media_path):
            return failure_response(f"Media file not found: {media_path}")
        ext = os.path.splitext(media_path)[1].lower()
        method, _ = _adapter_media_method(ext, (ext in _VOICE_EXTS and is_voice) or ext in _AUDIO_EXTS)
        media_metadata = metadata
        if alert_fields.get("alert_redirect"):
            # The original thread root is not present in ALERTS; do not emit a dangling relation.
            media_metadata = {
                key: value for key, value in (metadata or {}).items()
                if key not in {"thread_id", "reply_to"}
            }
        last_result = await getattr(adapter, method)(result_chat_id, media_path, metadata=media_metadata)
        remember_destination(last_result)
        if not last_result.success:
            return failure_response(f"Matrix media send failed: {last_result.error}", last_result)
    if last_result is None:
        return {"error": _NO_DELIVERABLE}
    response = _success(
        "matrix", result_chat_id, message_id=last_result.message_id,
        continuation_message_ids=getattr(last_result, "continuation_message_ids", ()),
    )
    response.update(send_result_delivery_fields(last_result))
    response.update(alert_fields)
    return response
