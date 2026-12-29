"""Workspace-move rehome of running sessions, bound-profile backend, ssh profile cwd precedence."""
import contextlib
import os
import threading
import types
import pytest
from tui_gateway import server

from ._helpers import (
    _HandleRepositories,
    _fakes_are_handles,
    _stored,
)


def test_persist_live_session_system_prompt_binds_session_cwd(monkeypatch, tmp_path):
    """The prompt rebuild after a live model switch must record the SESSION's
    working directory, not the process TERMINAL_CWD.

    The function runs on the RPC dispatcher thread (model.switch, config.set
    model). On that thread the _SESSION_CWD contextvar is not set, so
    resolve_agent_cwd() falls back to TERMINAL_CWD, which the desktop pins
    to the home directory. The wrong cwd line then persists into the stored
    prompt. Later turns restore the stored bytes without change (the
    prologue rebuilds only when _cached_system_prompt is None), so the
    poisoned line never self-heals.
    """
    session_cwd = tmp_path / "project"
    session_cwd.mkdir()
    process_cwd = tmp_path / "home-fallback"
    process_cwd.mkdir()
    monkeypatch.setenv("TERMINAL_CWD", str(process_cwd))

    persisted = {}

    class FakeAgent:
        model = "test-model"
        provider = "test"
        session_id = "cwd-test-session"
        _cached_system_prompt = None
        _session_db = None

        def _build_system_prompt(self, system_message=None):
            # The real builder embeds resolve_agent_cwd() via
            # prompt_builder.build_environment_hints().
            from agent.runtime_cwd import resolve_agent_cwd

            return f"Current working directory: {resolve_agent_cwd()}"

    class FakeDB:
        pass

    class FakeSessions:
        def update_system_prompt(self, session_id, prompt):
            persisted["prompt"] = prompt

    persistence = types.SimpleNamespace(sessions=FakeSessions())
    monkeypatch.setattr(
        server, "_persistence_for", lambda db: contextlib.nullcontext(persistence if isinstance(db, FakeDB) else None))
    agent = FakeAgent()
    agent._session_db = FakeDB()
    session = {
        "agent": agent,
        "session_key": "cwd-test-session",
        "cwd": str(session_cwd),
        "explicit_cwd": True,
        "profile_home": None,
    }

    # A bare thread has no _SESSION_CWD contextvar — the RPC dispatcher shape.
    result = {}

    def dispatcher_thread():
        server._persist_live_session_system_prompt(session)
        result["cached"] = agent._cached_system_prompt

    t = threading.Thread(target=dispatcher_thread)
    t.start()
    t.join()

    expected = f"Current working directory: {session_cwd}"
    assert result["cached"] == expected, result["cached"]
    assert persisted["prompt"] == expected, persisted["prompt"]


def test_workspace_move_rehomes_running_session(monkeypatch, tmp_path):
    """An explicit Move-to-project must win for a RUNNING session: the stored
    row and the live runtime session re-anchor together, never a UI-vs-db
    disagreement (#86626)."""
    target = "stored-running-session"
    new_cwd = tmp_path / "dest-project"
    new_cwd.mkdir()
    captured = {}

    class FakeDB(_HandleRepositories):
        def get(self, session_id):
            return _stored({"id": session_id})

        def update_cwd(self, session_id, cwd, git_branch=None, git_repo_root=None, *, replace_git_meta=False):
            captured["row_update"] = (session_id, cwd)

        def close(self):
            pass

    import contextlib

    @contextlib.contextmanager
    def _fake_db(_params, *, writer=False):
        yield FakeDB()

    monkeypatch.setattr(server, "_profile_db", _fake_db)
    _fakes_are_handles(monkeypatch, FakeDB)
    monkeypatch.setattr(
        server.git_probe,
        "branch",
        lambda cwd: "main",
    )
    monkeypatch.setattr(
        server.git_probe,
        "common_repo_root",
        lambda cwd: str(new_cwd),
    )

    live = {"session_key": target, "running": True, "cwd": str(tmp_path / "old-project")}
    server._sessions["live-sid"] = live
    monkeypatch.setattr(server, "_register_session_cwd", lambda _session: None)

    res = server._methods["session.workspace.move"](
        "rid",
        {"session_key": target, "cwd": str(new_cwd)},
    )

    assert "error" not in res, res
    assert captured["row_update"] == (target, str(new_cwd))
    assert live["cwd"] == str(new_cwd)
    assert live.get("explicit_cwd") is True


def test_load_cfg_raw_sees_replacement_with_pinned_mtime_and_size(monkeypatch, tmp_path):
    """#111105: the raw-config cache must not serve (and later write back) a stale document after a
    same-size replacement that keeps the old mtime."""
    import shutil

    cfg = tmp_path / "config.yaml"
    cfg.write_text("model:\n  default: bbbb-route\n", encoding="utf-8")
    monkeypatch.setattr(server, "_active_config_path", lambda: cfg)
    monkeypatch.setattr(server, "_cfg_cache", None)
    monkeypatch.setattr(server, "_cfg_sig", None)
    monkeypatch.setattr(server, "_cfg_path", None)
    assert server._load_cfg_raw()["model"]["default"] == "bbbb-route"
    st = cfg.stat()
    other = tmp_path / "other.yaml"
    other.write_text("model:\n  default: aaaa-route\n", encoding="utf-8")
    # ctime ticks at the kernel's coarse clock (~4 ms): an in-place rewrite inside the tick of the
    # cached read leaves every stat field equal. Wait until the fs clock has passed that ctime.
    while other.stat().st_ctime_ns <= st.st_ctime_ns:
        os.utime(other)
    shutil.copy2(other, cfg)
    os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert server._load_cfg_raw()["model"]["default"] == "aaaa-route"


def test_session_create_uses_bound_profile_backend_not_launch(monkeypatch, tmp_path):
    """The regression: launch profile is LOCAL, the session is bound to an SSH profile.
    session.create must read the BOUND profile's backend, keep the remote cwd, and mark it
    explicit — not drop it to the launch dir."""
    remote = "/home/felix/projects/xsd-parser"
    assert not os.path.isdir(remote)
    # Launch process looks local; only the bound profile is ssh.
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.delenv("TERMINAL_CWD", raising=False)
    (tmp_path / "config.yaml").write_text("terminal:\n  backend: ssh\n", encoding="utf-8")
    monkeypatch.setattr(server, "_profile_home", lambda name: tmp_path if name == "felix" else None)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda sid: None)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)

    resp = server._methods["session.create"]("r1", {"cols": 80, "cwd": remote, "profile": "felix"})
    sid = resp["result"]["session_id"]
    session = server._sessions[sid]
    try:
        assert session["cwd"] == remote  # not dropped to getcwd()
        assert session["explicit_cwd"] is True
    finally:
        server._sessions.pop(sid, None)


def test_workspace_move_accepts_remote_dir_for_bound_ssh_profile(monkeypatch, tmp_path):
    """session.workspace.move must not reject a remote project dir that does not
    exist on the host when the bound profile is ssh (the 'working directory does
    not exist' error the user hit). Local profiles keep the isdir guard."""
    remote = "/home/felix/projects/xsd-parser"
    assert not os.path.isdir(remote)
    monkeypatch.setenv("TERMINAL_ENV", "local")  # launch looks local
    (tmp_path / "config.yaml").write_text("terminal:\n  backend: ssh\n", encoding="utf-8")
    monkeypatch.setattr(server, "_profile_home", lambda name: tmp_path if name == "felix" else None)

    class _DB(_HandleRepositories):
        def get(self, key):
            return _stored({"session_key": key})
        def update_cwd(self, *a, **k):
            return 1
    monkeypatch.setattr(server, "_profile_db", lambda params, **_kw: contextlib.nullcontext(_DB()))
    _fakes_are_handles(monkeypatch, _DB)
    monkeypatch.setattr(server.git_probe, "branch", lambda c: None)
    monkeypatch.setattr(server.git_probe, "common_repo_root", lambda c: None)

    resp = server._methods["session.workspace.move"](
        "r1", {"session_key": "sk1", "cwd": remote, "profile": "felix"})
    assert "result" in resp, resp
    assert resp["result"]["cwd"] == remote


@pytest.mark.parametrize("launch_backend", ["ssh", "local"])
def test_ssh_named_profile_cwd_beats_launch_terminal_cwd(monkeypatch, tmp_path, launch_backend):
    """A named SSH profile's terminal.cwd is on the remote. The desktop must use
    it even when that path does not exist on this host and the process
    TERMINAL_CWD still names the launch profile."""
    remote = "/home/kali"
    launch = "/home/ubuntu/hermes_sync"
    assert not os.path.isdir(remote)
    home = tmp_path / "hunter"
    home.mkdir()
    (home / "config.yaml").write_text(
        "terminal:\n  backend: ssh\n  cwd: /home/kali\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TERMINAL_ENV", launch_backend)
    monkeypatch.setenv("TERMINAL_CWD", launch)
    monkeypatch.setattr(server, "_profile_home", lambda name: home if name == "hunter" else None)

    assert server._completion_cwd(
        {"profile": "hunter", "cwd": launch, "cwd_explicit": False}
    ) == remote
    assert server._terminal_task_cwd(
        {"cwd": launch, "explicit_cwd": False, "profile_home": str(home)}
    ) == remote
    assert server._terminal_task_cwd(
        {"cwd": "/opt/picked", "explicit_cwd": True, "profile_home": str(home)}
    ) == "/opt/picked"
    # A local launch profile must not "heal" the remote dir to its nearest host ancestor (/home).
    assert server._display_session_cwd({"cwd": remote, "profile_home": str(home)}) == remote
    # "~" names the REMOTE user's home, never this host's.
    (home / "config.yaml").write_text("terminal:\n  backend: ssh\n  cwd: ~/proj\n", encoding="utf-8")
    assert server._completion_cwd({"profile": "hunter", "cwd": launch, "cwd_explicit": False}) == "~/proj"
    # No terminal.cwd: the remote default is ~, never the launch profile's host cwd.
    (home / "config.yaml").write_text("terminal:\n  backend: ssh\n", encoding="utf-8")
    assert server._completion_cwd({"profile": "hunter"}) == "~"
    assert server._terminal_task_cwd({"cwd": launch, "explicit_cwd": False, "profile_home": str(home)}) == "~"


def test_named_profile_without_backend_stays_local_under_ssh_launch(monkeypatch, tmp_path):
    """A named profile that declares no terminal.backend is local; the launch profile's ssh backend must not
    turn its terminal.cwd into a remote path."""
    home = tmp_path / "plain"
    home.mkdir()
    (home / "config.yaml").write_text("terminal:\n  cwd: /srv/not-on-this-host\n", encoding="utf-8")
    launch = str(tmp_path)
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setattr(server, "_profile_home", lambda name: home if name == "plain" else None)

    assert server._completion_cwd({"profile": "plain", "cwd": launch, "cwd_explicit": False}) == launch
