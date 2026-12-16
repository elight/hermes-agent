"""model.options curation, model key save lifecycle, prompt.submit build-window paths."""
import types
from unittest.mock import Mock, patch
from tui_gateway import server

from ._helpers import (
    _ImmediateThread,
    _inline_spawn_context_thread,
    _session,
    _threading_shim,
)


# --------------------------------------------------------------------------
# model.options — curated-list parity with `hermes model` and classic /model
# --------------------------------------------------------------------------


def test_model_options_does_not_overwrite_curated_models(monkeypatch):
    """The TUI model.options handler must surface the same curated model
    list as `hermes model` and the classic CLI /model picker.

    Regression: earlier versions of this handler unconditionally replaced
    each provider's curated ``models`` field with ``provider_model_ids()``
    (live /models catalog).  That pulled in hundreds of non-agentic models
    for providers like Nous whose /models endpoint returns image/video
    generators, rerankers, embeddings, and TTS models alongside chat models.
    """
    curated_providers = [
        {
            "slug": "nous",
            "name": "Nous",
            "models": ["moonshotai/kimi-k2.5", "anthropic/claude-opus-4.7"],
            "total_models": 30,
            "source": "built-in",
            "is_current": False,
            "is_user_defined": False,
        },
    ]

    monkeypatch.setattr(
        server,
        "_load_cfg",
        lambda: {"providers": {}, "custom_providers": []},
    )

    with patch(
        "hermes_cli.model_switch.list_authenticated_providers",
        return_value=curated_providers,
    ):
        # If provider_model_ids gets called at all, the handler is still
        # overwriting curated with live — that's the regression we're
        # guarding against.
        with patch("hermes_cli.models.provider_model_ids") as live_fetch:
            resp = server._methods["model.options"](99, {"session_id": ""})

    assert "result" in resp, resp
    providers = resp["result"]["providers"]
    nous = next((p for p in providers if p.get("slug") == "nous"), None)
    assert nous is not None
    assert nous["models"] == [
        "moonshotai/kimi-k2.5",
        "anthropic/claude-opus-4.7",
    ]
    assert nous["total_models"] == 30
    # Handler must not consult the live catalog — curated is the truth.
    live_fetch.assert_not_called()


def test_model_options_propagates_list_exception(monkeypatch):
    """If list_authenticated_providers itself raises, surface as an RPC
    error rather than swallowing to a blank picker."""
    monkeypatch.setattr(
        server,
        "_load_cfg",
        lambda: {"providers": {}, "custom_providers": []},
    )
    with patch(
        "hermes_cli.model_switch.list_authenticated_providers",
        side_effect=RuntimeError("catalog blew up"),
    ):
        resp = server._methods["model.options"](77, {"session_id": ""})
    assert "error" in resp
    assert resp["error"]["code"] == 5033
    assert "catalog blew up" in resp["error"]["message"]


def test_model_options_preserves_canonical_custom_row_after_agent_init(monkeypatch):
    from hermes_cli.inventory import ConfigContext

    class _Agent:
        provider = "custom"
        model = "qwen3.6:35b-65k"
        base_url = "http://127.0.0.1:11434/v1"

    server._sessions["custom-session"] = _session(agent=_Agent())
    monkeypatch.setattr(server, "_resolve_model", lambda: "")
    monkeypatch.setattr(
        "hermes_cli.inventory.load_picker_context",
        lambda: ConfigContext(
            current_provider="custom:local-ollama",
            current_model="qwen3.6:35b-65k",
            current_base_url="http://127.0.0.1:11434/v1",
            user_providers={},
            custom_providers=[],
        ),
    )
    canonical = Mock(return_value="custom:local-ollama")
    monkeypatch.setattr(
        "hermes_cli.runtime_provider.canonical_custom_identity",
        canonical,
    )
    monkeypatch.setattr(
        "hermes_cli.model_switch.list_authenticated_providers",
        lambda **_kwargs: [
            {
                "slug": "custom:local-ollama",
                "name": "Local Ollama",
                "is_current": True,
                "is_user_defined": True,
                "models": ["qwen3.6:35b-65k"],
                "total_models": 1,
            },
            {
                "slug": "anthropic",
                "name": "Anthropic",
                "is_current": False,
                "is_user_defined": False,
                "models": ["claude-sonnet-4.6"],
                "total_models": 1,
            },
        ],
    )
    monkeypatch.setattr(
        "hermes_cli.auth.is_provider_explicitly_configured",
        lambda _slug: False,
    )
    # A host signed in to Claude Code / Anthropic OAuth would otherwise keep the anthropic row.
    monkeypatch.setattr("hermes_cli.inventory._anthropic_oauth_credentials_present", lambda: False)
    monkeypatch.setattr("hermes_cli.inventory._apply_pricing", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("hermes_cli.inventory._apply_capabilities", lambda *_args, **_kwargs: None)

    resp = server._methods["model.options"](
        102,
        {"session_id": "custom-session", "explicit_only": True},
    )

    assert "result" in resp, resp
    assert resp["result"]["provider"] == "custom:local-ollama"
    assert [row["slug"] for row in resp["result"]["providers"]] == [
        "custom:local-ollama"
    ]


def test_model_save_key_uses_credential_lifecycle_and_picker_context(monkeypatch):
    env_var = "TEST_PROVIDER_API_KEY"
    agent = object()
    picker_ctx = object()
    provider = {
        "slug": "test-provider",
        "name": "Test Provider",
        "models": ["test-model"],
        "total_models": 1,
    }
    server._sessions["save-key-session"] = _session(agent=agent)
    monkeypatch.setattr(
        "hermes_cli.auth.PROVIDER_REGISTRY",
        {
            "test-provider": types.SimpleNamespace(
                name="Test Provider",
                auth_type="api_key",
                api_key_env_vars=(env_var,),
            )
        },
    )
    monkeypatch.setattr("hermes_cli.config.is_managed", lambda: False)
    save_credential = Mock()
    monkeypatch.setattr(
        "hermes_cli.credential_lifecycle.save_provider_env_credential",
        save_credential,
    )
    picker_context = Mock(return_value=picker_ctx)
    monkeypatch.setattr(server, "_model_picker_context", picker_context)
    build_payload = Mock(return_value={"providers": [provider]})
    monkeypatch.setattr(
        "hermes_cli.inventory.build_models_payload",
        build_payload,
    )
    monkeypatch.setenv(env_var, "previous-value")
    fake_key = "replacement-" + "value"

    resp = server._methods["model.save_key"](
        103,
        {
            "slug": "test-provider",
            "api_key": fake_key,
            "session_id": "save-key-session",
        },
    )

    assert "result" in resp, resp
    assert resp["result"]["provider"] == {**provider, "authenticated": True}
    save_credential.assert_called_once_with(env_var, fake_key)


def test_model_save_key_reconciles_the_launch_profiles_stale_setup_record(monkeypatch, tmp_path):
    """The gated picker's own chat waits on ``setup.status``, which answers from the boot record:
    a key saved for the launch profile must flip a ``False`` record (+ ``setup.ready``) at once;
    a key saved for another profile (``profile`` param) must leave the launch record alone."""
    from hermes_cli import free_tier_bootstrap as fb

    monkeypatch.setattr("hermes_cli.auth.PROVIDER_REGISTRY", {"test-provider": types.SimpleNamespace(
        name="Test Provider", auth_type="api_key", api_key_env_vars=("TEST_PROVIDER_API_KEY",))})
    monkeypatch.setattr("hermes_cli.config.is_managed", lambda: False)
    monkeypatch.setattr("hermes_cli.credential_lifecycle.save_provider_env_credential", Mock())
    monkeypatch.setattr("hermes_cli.inventory.build_models_payload", Mock(return_value={"providers": []}))
    monkeypatch.setenv("TEST_PROVIDER_API_KEY", "previous-value")  # save_key exports the new key
    monkeypatch.setattr(fb, "_inventory_other_providers", lambda: True)
    monkeypatch.setattr(fb, "_resolve_inference", lambda: "test-provider")
    broadcasts = []
    monkeypatch.setattr(fb, "_broadcast", broadcasts.append)
    other_home = tmp_path / "profiles" / "other"  # model.save_key is profile scoped: "other" must exist
    other_home.mkdir(parents=True)
    monkeypatch.setattr(server, "_profile_home", lambda name: other_home if name == "other" else None)
    fb.reset_for_tests()
    stale = fb.SetupRecord(provider_configured=False, inference_provider="", free_tier_account=False,
                           has_identity=False, other_providers=False)
    with fb._lock:
        fb._record, fb._started = stale, True
        fb._done.set()
    try:
        params = {"slug": "test-provider", "api_key": "k-" + "1"}
        assert "result" in server._methods["model.save_key"](104, {**params, "profile": "other"})
        assert fb.current_record() is stale and broadcasts == [], "another profile's key is not ours"
        assert "result" in server._methods["model.save_key"](105, params)
        record = fb.current_record()
        assert record.provider_configured is True and record.inference_provider == "test-provider"
        assert broadcasts == [record]
    finally:
        fb.reset_for_tests()


# ---------------------------------------------------------------------------
# prompt.submit — auto-title
# ---------------------------------------------------------------------------


def test_prompt_submit_releases_old_history_before_heap_trim(monkeypatch, tmp_path):
    """The post-turn heap trim must run after the turn's pre-turn history snapshots are dropped:
    malloc_trim cannot return pages still referenced, so a retained snapshot of a large tool
    result pins them for the life of the process. Observed through a weak reference to the old
    message, not by reading the finisher's local variable names."""
    import contextlib
    import gc
    import weakref

    class _Msg(dict):
        """dict itself is not weakref-able."""

    observed = {}
    order = []

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kw):
            return {"final_response": "reply", "messages": [{"role": "assistant", "content": "reply"}]}

    def _trim(**_kwargs):
        order.append("trim")
        gc.collect()
        observed["alive_at_trim"] = old_ref() is not None

    old = _Msg(role="tool", tool_call_id="old", content="x" * 20_000)
    old_ref = weakref.ref(old)
    session = _session(agent=_Agent())
    profile_home = tmp_path / "profiles" / "worker"
    profile_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    session["profile_home"] = str(profile_home)
    session["history"] = [old]
    del old
    server._sessions["sid_trim"] = session
    try:
        monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
        import agent.memory_provider as _memory_provider  # t_b38f0229 seam
        monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
        monkeypatch.setattr(server, "_get_usage", lambda _a: {})
        monkeypatch.setattr(server, "render_message", lambda _t, _c: "")
        monkeypatch.setattr(server, "_emit", lambda *a: None)
        profile = types.SimpleNamespace(reset=lambda: order.append("reset_profile"))  # released after trim
        monkeypatch.setattr(server, "_profile_runtime_scope_tokens", lambda _home, **_kw: profile)
        monkeypatch.setattr(server, "_session_profile_runtime_scope", lambda _session, **_kw: contextlib.nullcontext())
        monkeypatch.setattr("hermes_cli.mem_trim.trim_memory", _trim)

        resp = server.handle_request(
            {"id": "1", "method": "prompt.submit", "params": {"session_id": "sid_trim", "text": "hi"}})

        assert resp is not None and resp.get("result")
        assert order == ["trim", "reset_profile"]
        assert observed["alive_at_trim"] is False, "a pre-turn history snapshot survived to the heap trim"
    finally:
        server._sessions.pop("sid_trim", None)


def test_prompt_submit_wires_live_title_rename_callback(monkeypatch):
    """The gateway hands the agent a hook so a new title repaints the sidebar.

    Titling itself moved into the shared turn prologue (agent/turn_context.py),
    so the gateway's only remaining job is delivering the rename event. Asserted
    by calling the hook the gateway installed and checking what it emits.
    """

    class _Agent:
        model = "gpt-5.6-sol"
        provider = "openai-codex"
        base_url = "https://chatgpt.example.test/backend-api/codex"
        api_key = object()
        api_mode = "codex_responses"

        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            return {
                "final_response": "Rome was founded in 753 BC.",
                "messages": [
                    {"role": "user", "content": "Tell me about Rome"},
                    {"role": "assistant", "content": "Rome was founded in 753 BC."},
                ],
            }

    agent = _Agent()
    server._sessions["sid"] = _session(agent=agent)
    emitted = []
    monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
    import agent.memory_provider as _memory_provider  # t_b38f0229 seam
    monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)
    monkeypatch.setattr(
        server, "_emit", lambda kind, sid, payload=None, **kw: emitted.append((kind, payload))
    )
    monkeypatch.setattr(server, "make_stream_renderer", lambda cols: None)
    monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
    monkeypatch.setattr(server, "_get_db", lambda: None)

    server.handle_request(
        {
            "id": "1",
            "method": "prompt.submit",
            "params": {"session_id": "sid", "text": "Tell me about Rome"},
        }
    )

    hook = getattr(agent, "_on_session_title", None)
    assert callable(hook), "gateway did not install a live title-rename hook"
    # Titling is two-stage, and a local surface wants both: the sidebar renames
    # off the derived slice instantly and sharpens when the model's lands. Only
    # the lanes that spend a rate-limited remote rename filter by stage.
    hook("tell me about rome", "derived")
    hook("Founding of Rome", "llm")
    assert [payload["title"] for kind, payload in emitted if kind == "session.title"] == [
        "tell me about rome",
        "Founding of Rome",
    ]
    assert (
        "session.title",
        {"session_id": "session-key", "title": "Founding of Rome"},
    ) in emitted


def test_prompt_submit_surfaces_backend_error_as_visible_text(monkeypatch):
    """When the backend fails with no visible response (e.g. invalid model slug
    → provider 4xx), the TUI must surface result['error'] as visible text
    instead of emitting a blank message.complete turn."""

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            return {
                "final_response": None,
                "messages": [],
                "api_calls": 0,
                "completed": False,
                "failed": True,
                "error": "HTTP 400: invalid model id 'kimi-k2.6'",
            }

    server._sessions["sid"] = _session(agent=_Agent())
    monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
    import agent.memory_provider as _memory_provider  # t_b38f0229 seam
    monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)

    emitted: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        server,
        "_emit",
        lambda event, sid, payload=None: emitted.append((event, sid, payload or {})),
    )
    monkeypatch.setattr(server, "make_stream_renderer", lambda cols: None)
    monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
    monkeypatch.setattr(server, "_get_db", lambda: None)

    server.handle_request(
        {
            "id": "1",
            "method": "prompt.submit",
            "params": {"session_id": "sid", "text": "hello"},
        }
    )

    complete_events = [e for e in emitted if e[0] == "message.complete"]
    assert complete_events, "expected message.complete to be emitted"
    payload = complete_events[-1][2]
    assert payload.get("status") == "error"
    text = payload.get("text", "")
    assert "invalid model id 'kimi-k2.6'" in text
    assert payload.get("error") == "HTTP 400: invalid model id 'kimi-k2.6'"


def test_prompt_submit_preserves_empty_response_without_error(monkeypatch):
    """An empty final_response with NO backend error must stay empty — do not
    synthesize an error string. Preserves the existing None/empty-sentinel
    semantics owned by downstream handlers."""

    class _Agent:
        def run_conversation(self, prompt, conversation_history=None, stream_callback=None, **_kwargs):
            return {
                "final_response": None,
                "messages": [],
                "api_calls": 1,
                "completed": True,
            }

    server._sessions["sid"] = _session(agent=_Agent())
    monkeypatch.setattr(server, "threading", _threading_shim(_ImmediateThread))
    import agent.memory_provider as _memory_provider  # t_b38f0229 seam
    monkeypatch.setattr(_memory_provider, "spawn_context_thread", _inline_spawn_context_thread)

    emitted: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        server,
        "_emit",
        lambda event, sid, payload=None: emitted.append((event, sid, payload or {})),
    )
    monkeypatch.setattr(server, "make_stream_renderer", lambda cols: None)
    monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
    monkeypatch.setattr(server, "_get_db", lambda: None)

    server.handle_request(
        {
            "id": "1",
            "method": "prompt.submit",
            "params": {"session_id": "sid", "text": "hello"},
        }
    )

    complete_events = [e for e in emitted if e[0] == "message.complete"]
    assert complete_events, "expected message.complete to be emitted"
    payload = complete_events[-1][2]
    # Status stays "complete" because no error flag was set
    assert payload.get("status") == "complete"
    # Text stays empty — we did NOT fabricate an "Error:" string
    text = payload.get("text", "")
    assert text in {"", None}, f"expected empty text, got {text!r}"
