"""Secret redaction for background-process results.

Moved verbatim from tools/process_registry.py (t_19d1fd72 merge-main leg) so that
file can grow past its line-count ceiling with main's cgroup wiring; the registry
re-imports the name, so every existing binding -- internal callers,
tools.process_manage_tool's top-level import, monkeypatch targets -- keeps working.
"""

from agent.redact import redact_sensitive_text, redact_terminal_output


def _redact_process_result(result: dict) -> dict:
    """Transform, then redact secrets from background-process output before it reaches the
    model, session.db and CLI, mirroring the foreground ``terminal`` pipeline (hook first,
    redaction after) so the two surfaces can't diverge. Respects ``security.redact_secrets``;
    ``redact_terminal_output`` picks ``code_file`` from the recorded command.

    The command string itself is also redacted in case it carried an inline credential. See #43025.
    """
    if not isinstance(result, dict):
        return result
    from tools.process_registry import process_registry, transform_process_output  # health: allow PLC0415 -- cycle: tools/process_registry.py re-imports THIS helper at module top for back-compat; a top-level import the other way would close the loop at import time

    command = result.get("command") or ""
    # The hook's task_id is the process OWNER's (poll/log/wait results carry only session_id).
    task_id = str(result.get("task_id") or "")
    if not task_id and (session := process_registry.get(str(result.get("session_id") or ""))) is not None:
        task_id = str(getattr(session, "task_id", "") or "")
    for key in ("output", "output_preview"):
        if isinstance(value := result.get(key), str) and value:
            value = transform_process_output(value, command=command, returncode=result.get("exit_code"), task_id=task_id)
            result[key] = redact_terminal_output(value, command)
    if isinstance(command, str) and command:
        result["command"] = redact_sensitive_text(command, code_file=True)
    return result
