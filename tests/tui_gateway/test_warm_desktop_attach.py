"""Warm desktop sessions must know the route their real agent was built on."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from tui_gateway import server


@pytest.fixture
def warm_box():
    state = SimpleNamespace(model="model-A", down=False, seen=[])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/gpu/warm":
                if state.down:
                    return self._send(503, {"error": "down"})
                return self._send(200, {
                    "warm_model": state.model,
                    "warm": {"model": state.model, "state": "ready"},
                })
            if self.path.rstrip("/").endswith("/models"):
                return self._send(200, {"object": "list", "data": [{
                    "id": state.model, "object": "model", "context_length": 200000,
                }]})
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            state.seen.append(body.get("model"))
            if body.get("model") != state.model:
                return self._send(404, {"error": {"message": "warm model changed", "code": "model_not_found"}})
            return self._send(200, {
                "id": "warm-test", "object": "chat.completion", "created": 1, "model": state.model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{httpd.server_port}/v1"
    try:
        yield state
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def _configure_home(home, url, monkeypatch):
    home.mkdir()
    (home / "config.yaml").write_text(json.dumps({
        "model": {"default": "gozer:warm", "provider": "custom:gozer"},
        "providers": {"gozer": {
            "name": "gozer", "api": url, "api_key": "test-key", "transport": "chat_completions",
        }},
        "fallback_providers": [],
        "auxiliary": {},
    }))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_IGNORE_RULES", "1")
    monkeypatch.setattr(server, "_hermes_home", home)
    monkeypatch.setattr(server, "_db", None)
    monkeypatch.setattr(server, "_db_error", None)
    monkeypatch.setattr(server, "_startup_system_prompt", lambda *_args: "")
    monkeypatch.setattr(server, "_load_enabled_toolsets", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(server, "_load_disabled_toolsets", list)
    monkeypatch.setattr("hermes_cli.mcp_startup.wait_for_mcp_discovery", lambda: None)
    monkeypatch.setattr("tui_gateway.entry.wait_for_mcp_discovery", lambda: None)
    server._drop_cfg_cache()


def test_real_make_agent_warm_attach_does_not_emit_a_false_first_switch(
    warm_box, tmp_path, monkeypatch,
):
    _configure_home(tmp_path / "home", warm_box.url, monkeypatch)

    agent = server._make_agent("sid", "key")
    assert agent.provider == "custom"
    assert agent.requested_provider == "custom:gozer"
    assert agent.model == "model-A"

    session = {"agent": agent, "session_key": "key"}
    monkeypatch.setitem(server._sessions, "sid", session)
    monkeypatch.setattr(server, "_register_session_cwd", lambda _current: None)
    monkeypatch.setattr(server, "_session_todo_state", lambda _current: None)
    monkeypatch.setattr(server, "_config_model_target", lambda: ("gozer:warm", "custom:gozer"))
    switches = []
    monkeypatch.setattr(
        server, "_apply_model_switch",
        lambda _sid, _session, raw, **_kwargs: switches.append(raw),
    )

    assert server._attach_built_agent("sid", session, agent)
    server._sync_agent_model_with_config("sid", session)

    assert switches == []


def test_real_rebuild_records_the_new_warm_route_before_switch_back(
    warm_box, tmp_path, monkeypatch,
):
    _configure_home(tmp_path / "home", warm_box.url, monkeypatch)
    agent = server._make_agent("sid", "key")
    session = {"agent": agent, "session_key": "key"}
    monkeypatch.setitem(server._sessions, "sid", session)
    monkeypatch.setattr(server, "_register_session_cwd", lambda _current: None)
    monkeypatch.setattr(server, "_session_todo_state", lambda _current: None)
    monkeypatch.setattr(server, "_config_model_target", lambda: ("gozer:warm", "custom:gozer"))
    monkeypatch.setattr(server, "_bind_build_profile_scopes", lambda _home: None)
    monkeypatch.setattr(server, "_release_build_profile_scopes", lambda _scopes: None)
    monkeypatch.setattr(server, "_transfer_db_to_agent", lambda *_args: False)
    switches = []
    monkeypatch.setattr(
        server, "_apply_model_switch",
        lambda _sid, _session, raw, **_kwargs: switches.append(raw),
    )

    assert server._attach_built_agent("sid", session, agent)
    server._sync_agent_model_with_config("sid", session)
    warm_box.model = "model-B"
    rebuilt = server._rebuild_session_agent("sid", session, session_id="key")
    assert rebuilt.model == "model-B"

    warm_box.model = "model-A"
    switches.clear()
    server._sync_agent_model_with_config("sid", session)

    assert switches == ["model-A --provider custom:gozer"]
