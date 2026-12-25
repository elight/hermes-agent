"""One connector enable must perform one config write, inside its mutation guard."""
from __future__ import annotations

import contextlib
import json

from hermes_cli import config
from tools.connectors import mcp
import tools.connectors.mcp_ops as ops


def test_connector_enable_writes_once_inside_server_mutation_guard(monkeypatch):
    state = {"mcp_servers": {"argus": {"command": "true", "enabled": False}}}
    guard = {"held": False}
    writes = []

    @contextlib.contextmanager
    def fake_guard(_name):
        guard["held"] = True
        try:
            yield
        finally:
            guard["held"] = False

    def load_config(*args, **kwargs):
        return json.loads(json.dumps(state))

    def save_config(config_value, *args, **kwargs):
        writes.append("inside guard" if guard["held"] else "outside guard")

    monkeypatch.setattr(config, "load_config", load_config)
    monkeypatch.setattr(config, "save_config", save_config)
    monkeypatch.setattr(ops, "load_config", load_config)
    monkeypatch.setattr(ops, "save_config", save_config)
    monkeypatch.setattr(ops, "server_mutation_guard", fake_guard)
    monkeypatch.setattr(ops, "sync_live_mcp_runtime", lambda *args, **kwargs: True)
    monkeypatch.setattr(ops, "config_write_scope", lambda _scope: contextlib.nullcontext())
    monkeypatch.setattr(
        "hermes_cli.web_routers._common.config_write_scope",
        lambda _scope: contextlib.nullcontext(),
    )

    mcp._McpBackend().enable("argus")

    assert writes == ["inside guard"]
