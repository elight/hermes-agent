"""Handle-process redaction and transform hooks (split of t_1d91de9b)."""

import json

from tools import process_manage_tool
from terminal_backends.process_registry import ProcessRegistry
from tests.tools.test_process_registry._helpers import _make_session

class TestHandleProcessRedaction:
    """`_handle_process` redacts background-process output before it reaches the
    model / session.db / CLI display — issue #43025.

    Mirrors the foreground `terminal` redaction so the two surfaces can't
    diverge. Env-dump commands (`printenv`/`env`) get the ENV-assignment pass
    so opaque tokens are masked; other commands stay on the code_file path.
    """

    def _setup(self, monkeypatch, command, output):
        import agent.redact as _r
        monkeypatch.setattr(_r, "_REDACT_ENABLED", True)
        reg = ProcessRegistry()
        sess = _make_session(sid="proc_redact1", command=command)
        sess.output_buffer = output
        sess.exited = True
        sess.exit_code = 0
        reg._running.clear()
        reg._finished[sess.id] = sess
        reg._running[sess.id] = sess
        monkeypatch.setattr("terminal_backends.process_registry.process_registry", reg)
        monkeypatch.setattr(process_manage_tool, "process_registry", reg)
        return process_manage_tool, sess

    def test_log_redacts_env_dump_opaque_token(self, monkeypatch):
        tool, sess = self._setup(
            monkeypatch, "printenv",
            "MY_SERVICE_TOKEN=abc123randomopaquetokenvalue999\nHOME=/home/u",
        )
        out = json.loads(tool._handle_process({"action": "log", "session_id": sess.id}))
        assert "abc123randomopaquetokenvalue999" not in out["output"]
        assert "HOME=/home/u" in out["output"]

    def test_poll_redacts_prefix_key(self, monkeypatch):
        tool, sess = self._setup(
            monkeypatch, "python app.py",
            "leaked OPENAI_API_KEY sk-proj-abc123def456ghi789jkl012 here",
        )
        out = json.loads(tool._handle_process({"action": "poll", "session_id": sess.id}))
        assert "abc123def456" not in out["output_preview"]

    def test_list_redacts_command_and_output(self, monkeypatch):
        """`process(action=list)` redacts command + output_preview — issue #77484.

        The list branch previously returned raw ``command[:200]`` and
        ``output_preview[-200:]`` with no redaction wrap, leaking inline
        secrets (unlike poll/log/wait/kill).
        """
        tool, _sess = self._setup(
            monkeypatch, "curl -H 'Authorization: Bearer sk-abc123def456ghi789jkl012345'",
            "opaque token sk-proj-AAAABBBBCCCCDDDDEEEEFFFFGGGG output",
        )
        out = json.loads(tool._handle_process({"action": "list"}))
        assert len(out["processes"]) >= 1
        entry = out["processes"][0]
        assert "sk-abc123def456ghi789jkl012345" not in entry["command"]
        assert "sk-proj-AAAABBBBCCCCDDDDEEEEFFFFGGGG" not in entry["output_preview"]
        assert "curl" in entry["command"]

    def test_disabled_passes_through(self, monkeypatch):
        import agent.redact as _r
        monkeypatch.setattr(_r, "_REDACT_ENABLED", False)
        reg = ProcessRegistry()
        sess = _make_session(sid="proc_redact2", command="printenv")
        sess.output_buffer = "CUSTOM_TOKEN=zzzopaque1234567890abcdef"
        sess.exited = True
        sess.exit_code = 0
        reg._running[sess.id] = sess
        monkeypatch.setattr("terminal_backends.process_registry.process_registry", reg)
        monkeypatch.setattr(process_manage_tool, "process_registry", reg)
        out = json.loads(process_manage_tool._handle_process({"action": "log", "session_id": sess.id}))
        assert "zzzopaque1234567890abcdef" in out["output"]


class TestHandleProcessTransformHook:
    """Background-process output goes through the same ``transform_terminal_output`` plugin seam
    as the foreground ``terminal`` result — issue #70760 — hook FIRST, redaction AFTER, so a
    replacement the plugin returns is still masked (the ordering the foreground path documents)."""

    def _setup(self, monkeypatch, output, *, hook):
        import agent.redact as _r
        monkeypatch.setattr(_r, "_REDACT_ENABLED", True)
        monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", hook)
        reg = ProcessRegistry()
        sess = _make_session(sid="proc_xform1", command="python app.py")
        sess.owner_task_id, sess.output_buffer = "task-bg", output  # owner = the caller (#108413)
        sess.exited = True
        sess.exit_code = 3
        reg._running[sess.id] = sess
        monkeypatch.setattr("terminal_backends.process_registry.process_registry", reg)
        monkeypatch.setattr(process_manage_tool, "process_registry", reg)
        return process_manage_tool, sess

    def test_poll_wait_log_kill_results_are_transformed(self, monkeypatch):
        seen = []

        def hook(hook_name, **kw):
            seen.append((hook_name, kw.get("command"), kw.get("returncode"), kw.get("task_id")))
            return ["REWRITTEN:" + kw["output"]] if hook_name == "transform_terminal_output" else []

        tool, sess = self._setup(monkeypatch, "raw line\n", hook=hook)
        for action, key in (("poll", "output_preview"), ("log", "output"), ("wait", "output"), ("kill", "output")):
            out = json.loads(tool._handle_process({"action": action, "session_id": sess.id}, task_id="task-bg"))
            assert out[key].startswith("REWRITTEN:raw line"), (action, out)
        assert [s for s in seen if s[0] == "transform_terminal_output"]
        # The hook sees the command, the recorded exit code (None while running) and the process
        # OWNER's task_id (the session's, not the caller's — a sibling polling a handed-off process
        # is still observing that owner's output).
        assert ("transform_terminal_output", "python app.py", 3, "t1") in seen

    def test_hook_replacement_is_still_redacted(self, monkeypatch):
        secret = "sk-proj-abc123def456ghi789jkl012mno345"
        tool, sess = self._setup(
            monkeypatch, "plain output",
            hook=lambda hook_name, **kw: [f"OPENAI_API_KEY={secret}"] if hook_name == "transform_terminal_output" else [],
        )
        out = json.loads(tool._handle_process({"action": "log", "session_id": sess.id}))
        assert secret not in out["output"]
        assert "OPENAI_API_KEY=" in out["output"]
