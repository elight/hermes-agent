"""Enabled-toolset loading, history_to_messages display projection, project-skill command dispatch."""
import json
import sys
import types
from tui_gateway import server

from ._helpers import (
    _session,
    _two_repo_project_skill_sessions,
)


def test_load_enabled_toolsets_prefers_tui_env(monkeypatch):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "web, terminal, ,memory")

    assert server._load_enabled_toolsets() == ["web", "terminal", "memory"]


def test_load_enabled_toolsets_filters_invalid_tui_env(monkeypatch, capsys):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "web, nope")
    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.plugins",
        types.SimpleNamespace(discover_plugins=lambda: None),
    )

    assert server._load_enabled_toolsets() == ["web"]
    assert "nope" in capsys.readouterr().err


def test_load_enabled_toolsets_accepts_plugin_env_after_discovery(monkeypatch):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "plugin_demo")

    import toolsets

    discovered = {"ready": False}
    original_validate = toolsets.validate_toolset

    def fake_validate(name):
        return name == "plugin_demo" and discovered["ready"] or original_validate(name)

    monkeypatch.setattr(toolsets, "validate_toolset", fake_validate)
    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.plugins",
        types.SimpleNamespace(
            discover_plugins=lambda: discovered.update({"ready": True})
        ),
    )

    assert server._load_enabled_toolsets() == ["plugin_demo"]


def test_load_enabled_toolsets_folds_project_into_focus_posture(monkeypatch):
    # Focus-mode coding posture returns before the config fallback, but it's
    # still a GUI-only resolver — `project` must come along so the desktop keeps
    # the project tools while sitting in a repo.
    monkeypatch.delenv("HERMES_TUI_TOOLSETS", raising=False)

    import agent.coding_context as cc

    monkeypatch.setattr(cc, "coding_selection", lambda **_: ["coding", "figma"])

    assert server._load_enabled_toolsets("tui") == ["coding", "figma", "project"]


def test_load_enabled_toolsets_honors_disabled_project_on_focus_path(monkeypatch):
    """#54433: focus/coding posture must not re-add `project` when disabled."""
    monkeypatch.delenv("HERMES_TUI_TOOLSETS", raising=False)

    import agent.coding_context as cc

    monkeypatch.setattr(cc, "coding_selection", lambda **_: ["coding", "figma"])
    monkeypatch.setattr(server, "_load_disabled_toolsets", lambda: ["project"])

    result = server._load_enabled_toolsets("tui")
    assert result == ["coding", "figma"]
    assert "project" not in result


def test_load_enabled_toolsets_honors_disabled_project_on_configured_fallback(
    monkeypatch,
):
    """#54433: configured/fallback path must not re-add disabled `project`."""
    monkeypatch.delenv("HERMES_TUI_TOOLSETS", raising=False)

    import agent.coding_context as cc
    import hermes_cli.tools_config as tools_config_mod

    monkeypatch.setattr(cc, "coding_selection", lambda **_: None)
    monkeypatch.setattr(
        tools_config_mod,
        "_get_platform_tools",
        lambda *_args, **_kwargs: {"memory", "web"},
    )
    monkeypatch.setattr(server, "_load_disabled_toolsets", lambda: ["project"])

    result = server._load_enabled_toolsets("tui")
    assert result == ["memory", "web"]
    assert "project" not in result


def test_with_session_toolsets_keeps_desktop_ui_when_project_disabled(monkeypatch):
    """#54433: a disabled name is subtracted from the client-surface fold-in, but
    ``desktop_ui`` — the client's own control surface — survives the subtraction."""
    monkeypatch.setattr(server, "_load_disabled_toolsets", lambda: ["project"])

    assert server._with_session_toolsets(["memory"], "desktop") == ["memory", "catalog", "desktop_ui"]
    # Nothing disabled: the fold-in keeps every client-surface toolset.
    monkeypatch.setattr(server, "_load_disabled_toolsets", lambda: None)
    assert server._with_session_toolsets(["memory"], "desktop") == ["memory", "catalog", "desktop_ui", "project"]


def test_load_enabled_toolsets_rejects_disabled_mcp_env(monkeypatch, capsys):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "mcp-off")
    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.plugins",
        types.SimpleNamespace(discover_plugins=lambda: None),
    )

    import hermes_cli.config as config_mod

    monkeypatch.setattr(
        config_mod,
        "read_raw_config",
        lambda: {"mcp_servers": {"mcp-off": {"enabled": False}}},
    )
    monkeypatch.setattr(
        config_mod, "load_config", lambda: {"platform_toolsets": {"cli": ["memory"]}}
    )

    # Sorted: ["memory", "project"]. `kanban` is a configurable opt-in and is
    # never recovered onto a saved list; `project` is GUI-only, folded in by
    # _load_enabled_toolsets. Toolsets inside their first release
    # (_RECENTLY_SHIPPED_TOOLSETS) are back-filled onto saved lists that never
    # offered them — allow those too.
    from hermes_cli.tools_config import _RECENTLY_SHIPPED_TOOLSETS

    result = server._load_enabled_toolsets()
    assert result is not None
    assert {"memory", "project"} <= set(result)
    assert "kanban" not in result
    assert set(result) - {"memory", "project"} <= _RECENTLY_SHIPPED_TOOLSETS
    err = capsys.readouterr().err
    assert "mcp-off" in err


def test_load_enabled_toolsets_falls_back_when_tui_env_invalid(monkeypatch, capsys):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "nope")
    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.plugins",
        types.SimpleNamespace(discover_plugins=lambda: None),
    )

    import hermes_cli.config as config_mod

    monkeypatch.setattr(
        config_mod, "load_config", lambda: {"platform_toolsets": {"cli": ["memory"]}}
    )

    from hermes_cli.tools_config import _RECENTLY_SHIPPED_TOOLSETS

    result = server._load_enabled_toolsets()
    assert result is not None
    assert {"memory", "project"} <= set(result)
    assert "kanban" not in result
    assert set(result) - {"memory", "project"} <= _RECENTLY_SHIPPED_TOOLSETS
    assert capsys.readouterr().err.strip()  # a fallback warning is printed


def test_load_enabled_toolsets_warns_when_config_fallback_fails(monkeypatch, capsys):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "nope")
    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.plugins",
        types.SimpleNamespace(discover_plugins=lambda: None),
    )

    import hermes_cli.config as config_mod

    monkeypatch.setattr(
        config_mod, "load_config", lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    assert server._load_enabled_toolsets() is None
    assert capsys.readouterr().err.strip()  # a warning is printed


def test_load_enabled_toolsets_honors_builtin_env_if_config_fails(monkeypatch):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "web")

    import hermes_cli.config as config_mod

    monkeypatch.setattr(
        config_mod, "load_config", lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    assert server._load_enabled_toolsets() == ["web"]


def test_load_enabled_toolsets_all_env_means_all(monkeypatch):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "all")

    assert server._load_enabled_toolsets() is None


def test_load_disabled_toolsets_reads_agent_config(monkeypatch):
    import hermes_cli.config as config_mod

    monkeypatch.setattr(
        config_mod,
        "load_config",
        lambda: {"agent": {"disabled_toolsets": ["browser"]}},
    )

    assert server._load_disabled_toolsets() == ["browser"]


def test_load_disabled_toolsets_none_when_unset_or_config_fails(monkeypatch):
    import hermes_cli.config as config_mod

    monkeypatch.setattr(config_mod, "load_config", lambda: {"agent": {"disabled_toolsets": []}})
    assert server._load_disabled_toolsets() is None

    monkeypatch.setattr(config_mod, "load_config", dict)
    assert server._load_disabled_toolsets() is None

    monkeypatch.setattr(
        config_mod, "load_config", lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert server._load_disabled_toolsets() is None


def test_load_enabled_toolsets_reports_disabled_mcp_separately(monkeypatch, capsys):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "web,mcp-off,nope")
    monkeypatch.setitem(
        sys.modules,
        "hermes_cli.plugins",
        types.SimpleNamespace(discover_plugins=lambda: None),
    )

    import hermes_cli.config as config_mod

    monkeypatch.setattr(
        config_mod,
        "read_raw_config",
        lambda: {"mcp_servers": {"mcp-off": {"enabled": False}}},
    )

    assert server._load_enabled_toolsets() == ["web"]
    err = capsys.readouterr().err
    assert "nope" in err
    assert "mcp-off" in err


def test_history_to_messages_preserves_tool_calls_for_resume_display():
    history = [
        {"role": "user", "content": "first prompt"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "function": {
                        "name": "search_files",
                        "arguments": json.dumps({"pattern": "resume"}),
                    },
                }
            ],
        },
        {"role": "tool", "content": "{}", "tool_call_id": "call_1"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "second prompt"},
    ]

    assert server._history_to_messages(history) == [
        {"role": "user", "text": "first prompt"},
        {
            "args": {"pattern": "resume"},
            "context": "resume",
            "name": "search_files",
            "role": "tool",
            "tool_call_id": history[2]["tool_call_id"],
        },
        {"role": "assistant", "text": "first answer"},
        {"role": "user", "text": "second prompt"},
    ]


def test_history_to_messages_types_the_failed_turn_boundary_for_resume():
    """Desktop keys the failed-turn boundary on ``display_kind`` (a room poller must not post it
    as the member's reply); rows written before the closer typed it are typed on read."""
    from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND, FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE

    history = [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": FAILED_TURN_NOTICE, "display_kind": FAILED_TURN_DISPLAY_KIND},
        {"role": "user", "content": "b"},
        {"role": "assistant", "content": PARTIAL_FAILED_TURN_NOTICE},  # legacy untyped row
        {"role": "user", "content": "c"},
        {"role": "assistant", "content": f"Quoting Hermes: {FAILED_TURN_NOTICE}"},  # a real reply
    ]

    assert [m.get("display_kind") for m in server._history_to_messages(history)] == [
        None, FAILED_TURN_DISPLAY_KIND, None, FAILED_TURN_DISPLAY_KIND, None, None,
    ]


def test_history_to_messages_drops_pure_compaction_scaffolding():
    from agent.context_compressor import (
        HISTORICAL_TASK_HEADING,
        SUMMARY_PREFIX,
        _SUMMARY_END_MARKER,
    )

    summary = (
        f"{SUMMARY_PREFIX}\n\n"
        f"{HISTORICAL_TASK_HEADING}\nold work\n\n"
        f"{_SUMMARY_END_MARKER}"
    )

    assert server._history_to_messages(
        [
            {"role": "user", "content": summary},
            {"role": "assistant", "content": "real answer"},
        ]
    ) == [{"role": "assistant", "text": "real answer"}]


def test_history_to_messages_preserves_live_ask_without_compaction_scaffolding():
    from agent.context_compressor import (
        HISTORICAL_TASK_HEADING,
        SUMMARY_PREFIX,
        _SUMMARY_END_MARKER,
    )

    carrier = (
        f"{SUMMARY_PREFIX}\n\n"
        f"{HISTORICAL_TASK_HEADING}\nold work\n\n"
        f"{_SUMMARY_END_MARKER}\n\n"
        "test the browser controller"
    )

    assert server._history_to_messages(
        [
            {
                "role": "user",
                "content": carrier,
                "tool_calls": [{"id": "stale"}],
                "reasoning": "internal compaction reasoning",
            }
        ]
    ) == [{"role": "user", "text": "test the browser controller"}]


def test_history_to_messages_unwraps_merged_assistant_carrier():
    from agent.context_compressor import (
        HISTORICAL_TASK_HEADING,
        SUMMARY_PREFIX,
        _MERGED_PRIOR_CONTEXT_HEADER,
        _MERGED_SUMMARY_DELIMITER,
        _SUMMARY_END_MARKER,
    )

    carrier = (
        f"{_MERGED_PRIOR_CONTEXT_HEADER}\n"
        "real completed answer\n\n"
        f"{_MERGED_SUMMARY_DELIMITER}\n\n"
        f"{SUMMARY_PREFIX}\n\n"
        f"{HISTORICAL_TASK_HEADING}\nold work\n\n"
        f"{_SUMMARY_END_MARKER}"
    )

    assert server._history_to_messages(
        [
            {
                "role": "assistant",
                "content": carrier,
                "tool_calls": [{"id": "stale"}],
                "reasoning_details": [{"summary": "internal"}],
            }
        ]
    ) == [{"role": "assistant", "text": "real completed answer"}]


def test_history_to_messages_ships_full_tool_args():
    # This is the display projection. `context` is an 80-char preview for
    # collapsed row titles. A renderer that shows the full call (the expanded
    # `$` transcript in the desktop) rebuilds it from `args`. When the
    # projection dropped the args, the preview truncation was permanent.
    long_command = "echo " + "x" * 200
    history = [
        {"role": "user", "content": "run it"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "function": {
                        "name": "terminal",
                        "arguments": json.dumps({"command": long_command}),
                    },
                }
            ],
        },
        {"role": "tool", "content": "{}", "tool_call_id": "call_1"},
    ]

    rows = server._history_to_messages(history)
    assert rows[1]["args"] == {"command": long_command}
    # The preview stays alongside for the collapsed title.
    assert rows[1]["context"]

    # A tool row with no recorded args keeps the old small shape.
    argless = server._history_to_messages(
        [{"role": "tool", "content": "{}", "tool_call_id": "missing"}]
    )
    assert "args" not in argless[0]


def test_tool_start_ships_full_args(monkeypatch):
    # The desktop rebuilds the expanded row's `$` transcript from args. When
    # only the 80-char `context` preview shipped, the expanded command was
    # truncated until tool.complete. tool.complete already ships full args to
    # every client, so tool.start does too. There is no per-client gate.
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        server, "_emit", lambda event_type, sid, payload: events.append((event_type, sid, payload))
    )
    long_command = "echo " + "y" * 200
    monkeypatch.setitem(
        server._sessions,
        "args-test",
        {"source": "desktop", "tool_progress_mode": "all", "tool_started_at": {}},
    )

    server._on_tool_start("args-test", "tool-1", "terminal", {"command": long_command})
    server._on_tool_start("args-test", "tool-2", "terminal", {})

    assert events[0][2]["args"] == {"command": long_command}
    # Empty args stay omitted. Argless tools get no noise key.
    assert "args" not in events[1][2]


def test_history_to_messages_keeps_reasoning_only_assistant_turn():
    # A thinking-only assistant turn (reasoning present, no visible text) is
    # persisted and recallable, but was dropped from the resumed session view
    # as "empty" -- so it vanished while the agent could still recall it from
    # the transcript. Keep it (with reasoning) so the desktop "Thinking…"
    # disclosure renders. (#44022)
    history = [
        {"role": "user", "content": "think about this"},
        {"role": "assistant", "content": "", "reasoning": "step-by-step thoughts"},
        {"role": "assistant", "content": "here is the answer"},
    ]

    assert server._history_to_messages(history) == [
        {"role": "user", "text": "think about this"},
        {"role": "assistant", "text": "", "reasoning": "step-by-step thoughts"},
        {"role": "assistant", "text": "here is the answer"},
    ]


def test_history_to_messages_still_drops_empty_assistant_without_reasoning():
    # A genuinely empty assistant turn (no text, no reasoning, no tool calls)
    # remains filtered out -- the fix only spares reasoning-bearing turns.
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "reasoning": ""},
        {"role": "assistant", "content": "   "},
        {"role": "assistant", "content": "real reply"},
    ]

    assert server._history_to_messages(history) == [
        {"role": "user", "text": "hi"},
        {"role": "assistant", "text": "real reply"},
    ]


def test_history_to_messages_renders_multimodal_content():
    # bb/gui preserves image URLs in the resume payload so the desktop
    # renderer's extractEmbeddedImages can pull them back out and display
    # the actual image instead of a placeholder. This also keeps the
    # resume payload in sync with the cached message.
    history = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look here"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
            ],
        },
        {"role": "assistant", "content": "saw it"},
    ]

    assert server._history_to_messages(history) == [
        {"role": "user", "text": "look here\ndata:image/png;base64,abc"},
        {"role": "assistant", "text": "saw it"},
    ]


def test_history_to_messages_strips_legacy_discord_triggering_note():
    # Rows written before the gateway persisted the authored text carry the model-facing
    # routing note in user ``content``; this projection heals them for TUI/web resume
    # (the desktop hydration strip is the same rule). Reply pointer and assistant rows are kept.
    from gateway.run_inbound import discord_triggering_note

    note = discord_triggering_note("123")
    history = [
        {"role": "user", "content": f"{note}\n\n[Replying to: hi]\nwhat is up"},
        {"role": "assistant", "content": f"echo: {note}"},
    ]

    assert server._history_to_messages(history) == [
        {"role": "user", "text": "[Replying to: hi]\nwhat is up"},
        {"role": "assistant", "text": f"echo: {note}"},
    ]


def test_history_to_messages_hides_gateway_system_markers():
    # Model-switch / personality notices are persisted as role=user [System: …]
    # rows so strict providers accept them mid-history, but they are model-facing
    # metadata -- never a user turn. They must not render as a user bubble on any
    # surface, and dropping them from the display projection also stops the
    # stored marker from shifting the desktop's user-message ordinals and
    # duplicating the optimistic prompt (#67603).
    history = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
        {
            "role": "user",
            "content": "[System: The active model for this chat has changed to k3.]",
        },
        {"role": "user", "content": "second question"},
        {"role": "assistant", "content": "second answer"},
        {
            "role": "user",
            "content": (
                "[System: The user has changed the assistant's personality. "
                "Adopt the new persona going forward.]"
            ),
        },
    ]

    assert server._history_to_messages(history) == [
        {"role": "user", "text": "first question"},
        {"role": "assistant", "text": "first answer"},
        {"role": "user", "text": "second question"},
        {"role": "assistant", "text": "second answer"},
    ]


def test_history_to_messages_drops_display_hidden_scaffolding():
    # A mid-stream steer persists an interrupted-turn checkpoint. When nothing
    # reached the screen the row carries only model-facing scaffolding and is
    # marked display_kind="hidden"; the scaffolded bytes live in the server-only
    # api_content sidecar for provider replay. This projection -- the single
    # display source every client reads -- must drop the row by its declared
    # display_kind, not just the "[System:" string convention, or the raw
    # "[This response was interrupted by a user correction.]" paints as an
    # assistant bubble (and api_content must never ship to a client).
    history = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": "[This response was interrupted by a user correction.]",
            "api_content": "[This response was interrupted by a user correction.]",
            "display_kind": "hidden",
        },
        {"role": "user", "content": "i love you"},
        {
            "role": "assistant",
            "content": "Love you too",
            "api_content": (
                "[This response was interrupted by a user correction.]\n\n"
                "Visible response before the interruption:\n\nLove you too"
            ),
        },
    ]

    projected = server._history_to_messages(history)

    assert projected == [
        {"role": "user", "text": "go"},
        {"role": "user", "text": "i love you"},
        {"role": "assistant", "text": "Love you too"},
    ]
    # Server-only sidecar never crosses the wire.
    assert all("api_content" not in m for m in projected)


def test_history_to_messages_projects_a_skill_turn_to_its_invocation():
    # A /skill invocation is persisted EXPANDED: the activation note plus the
    # entire skill body. That payload is model-facing scaffolding -- this
    # projection is the single display source every client reads, so it must
    # hand back the invocation the user typed and never the body. Without it a
    # chat bubble renders the whole skill as if the user had written it.
    scaffolded = (
        '[IMPORTANT: The user has invoked the "work" skill, indicating they '
        "want you to follow its instructions. The full skill content is "
        "loaded below.]\n\n"
        "# /work\n\nSPIN UP A WORKTREE, never the primary checkout.\n\n"
        "The user has provided the following instruction alongside the skill "
        "invocation: fix the title leak"
    )

    history = [
        {"role": "user", "content": scaffolded},
        {"role": "assistant", "content": "on it"},
    ]

    assert server._history_to_messages(history) == [
        {
            "role": "user",
            "text": "/work fix the title leak",
            "display_kind": "skill_invocation",
        },
        {"role": "assistant", "text": "on it"},
    ]


def test_history_to_messages_projects_a_bare_skill_turn_to_the_command():
    scaffolded = (
        '[IMPORTANT: The user has invoked the "work" skill, indicating they '
        "want you to follow its instructions. The full skill content is "
        "loaded below.]\n\n# /work\n\nSPIN UP A WORKTREE."
    )

    assert server._history_to_messages([{"role": "user", "content": scaffolded}]) == [
        {"role": "user", "text": "/work", "display_kind": "skill_invocation"}
    ]


def test_expand_skill_invocation_for_replay_round_trips_the_projection(
    tmp_path, monkeypatch
):
    # Rewind/regenerate replays a turn from what the transcript SHOWS, and a
    # skill turn shows its invocation. Re-running that verbatim would send the
    # agent the literal "/work fix it" instead of the skill, so the server
    # re-expands it — the exact inverse of _skill_scaffold_projection, with the
    # body never leaving the server.
    from agent import skill_commands
    from agent import skill_utils
    from tools import skills_tool

    skills_dir = tmp_path / "skills"
    (skills_dir / "worktree-kickoff").mkdir(parents=True)
    (skills_dir / "worktree-kickoff" / "SKILL.md").write_text(
        "---\nname: worktree-kickoff\ndescription: Spin up a worktree\n---\n\n"
        "# kickoff\n\nSPIN UP A WORKTREE, never the primary checkout.\n"
    )
    monkeypatch.setattr(skills_tool, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(skill_utils, "get_external_skills_dirs", lambda *a, **k: [])
    monkeypatch.setattr(skill_commands, "_skill_commands_by_key", {})
    skill_commands.scan_skill_commands()

    expanded = server._expand_skill_invocation_for_replay(
        "/worktree-kickoff fix it", "task-1"
    )

    assert "SPIN UP A WORKTREE" in expanded
    assert server._skill_scaffold_projection(expanded) == "/worktree-kickoff fix it"


def test_expand_skill_invocation_for_replay_leaves_ordinary_text_alone(monkeypatch):
    from agent import skill_commands
    from agent import skill_utils

    monkeypatch.setattr(skill_utils, "get_external_skills_dirs", lambda *a, **k: [])
    monkeypatch.setattr(skill_commands, "_skill_commands_by_key", {})

    assert server._expand_skill_invocation_for_replay("just words", "t") == "just words"
    # A core slash command is not a skill — nothing to expand.
    assert server._expand_skill_invocation_for_replay("/status", "t") == "/status"


def test_command_dispatch_and_catalog_resolve_project_skills_from_the_session_cwd(tmp_path, monkeypatch):
    # TUI/desktop: the RPC thread has no session context and the terminal scope / process env resolve a
    # placeholder ``terminal.cwd`` to $HOME, so project skills of the session's repo never registered and
    # ``/<name>`` died with "not a quick/plugin/bundle/skill command". Two sessions in two trusted repos
    # in ONE process must each catalog and dispatch their own repo's skill (the cached registry is
    # keyed by project root, not just platform + home).
    from agent import skill_utils

    _two_repo_project_skill_sessions(tmp_path, monkeypatch)
    for sid, own, other in (("sid-a", "alpha-skill", "beta-skill"), ("sid-b", "beta-skill", "alpha-skill")):
        catalog = server._methods["commands.catalog"]("c", {"session_id": sid})["result"]
        assert f"/{own}" in catalog["skills"] and f"/{other}" not in catalog["skills"]
        res = server._methods["command.dispatch"]("d", {"name": own, "arg": "go", "session_id": sid})
        assert res["result"]["type"] == "skill", res
        assert f"BODY OF {own.upper()}" in res["result"]["message"]
        miss = server._methods["command.dispatch"]("m", {"name": other, "arg": "", "session_id": sid})
        assert miss["error"]["code"] == 4018
    # Nothing leaks past the RPC: the thread's logical cwd is unbound again.
    assert skill_utils.find_project_root() is None


def test_command_dispatch_reviews_staged_skill_writes(tmp_path, monkeypatch):
    # #98330/#118812: command.dispatch is the desktop/TUI FALLBACK stage when the slash
    # worker cannot start. With no /skills route there, a failed worker turned every
    # review command into the routing refusal, stranding staged writes with no surface
    # left. The review slice (pending/approve/reject/diff/approval) must answer; the
    # CLI-hub mutations must keep refusing.
    from tools import write_approval as wa

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("skills:\n  write_approval: true\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    rec = wa.stage_write(
        wa.SKILLS,
        {"action": "create", "name": "demo-review",
         "content": "---\nname: demo-review\ndescription: Use when testing staged review.\n---\n\nBody.\n"},
        summary="create demo-review", origin="background_review")
    server._sessions["sid-wa"] = _session(profile_home=str(home))
    try:
        pending = server._methods["command.dispatch"](
            "d1", {"name": "skills", "arg": "pending", "session_id": "sid-wa"})
        assert pending["result"]["type"] == "exec", pending
        assert rec["id"] in pending["result"]["output"]
        assert "demo-review" in pending["result"]["output"]

        diff = server._methods["command.dispatch"](
            "d2", {"name": "skills", "arg": f"diff {rec['id']}", "session_id": "sid-wa"})
        assert diff["result"]["type"] == "exec", diff
        assert "demo-review" in diff["result"]["output"]

        reject = server._methods["command.dispatch"](
            "d3", {"name": "skills", "arg": f"reject {rec['id']}", "session_id": "sid-wa"})
        assert "Rejected pending skills write" in reject["result"]["output"], reject
        assert wa.pending_count(wa.SKILLS) == 0

        # The hub mutations are NOT routed — the desktop allowlist mirrors this refusal.
        refused = server._methods["command.dispatch"](
            "d4", {"name": "skills", "arg": "install demo", "session_id": "sid-wa"})
        assert refused["error"]["code"] == 4018, refused
    finally:
        server._sessions.pop("sid-wa", None)


def test_command_dispatch_skills_gate_off_answers_instead_of_refusing(tmp_path, monkeypatch):
    # Gateway parity: the gate being off must not strand writes that are already staged,
    # and with an empty pile it points at the toggle instead of the routing refusal.
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("skills:\n  write_approval: false\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    server._sessions["sid-wa"] = _session(profile_home=str(home))
    try:
        res = server._methods["command.dispatch"](
            "d", {"name": "skills", "arg": "pending", "session_id": "sid-wa"})
        assert res["result"]["type"] == "exec", res
        assert "write_approval" in res["result"]["output"], res
    finally:
        server._sessions.pop("sid-wa", None)


def test_command_dispatch_memory_pending_reviews_staged_writes(tmp_path, monkeypatch):
    # Same fallback for /memory (#118812): the store must resolve under the session's
    # profile home, applying the write on approve instead of dropping it.
    from tools import write_approval as wa

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("memory:\n  write_approval: true\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    wa.stage_write(wa.MEMORY, {"action": "add", "target": "memory", "content": "dispatched fact"},
                   summary="add dispatched fact", origin="foreground")
    server._sessions["sid-wa"] = _session(profile_home=str(home))
    try:
        res = server._methods["command.dispatch"](
            "d1", {"name": "memory", "arg": "pending", "session_id": "sid-wa"})
        assert res["result"]["type"] == "exec", res
        assert "dispatched fact" in res["result"]["output"]

        approve = server._methods["command.dispatch"](
            "d2", {"name": "memory", "arg": "approve all", "session_id": "sid-wa"})
        assert "Approved 1" in approve["result"]["output"], approve
        assert wa.pending_count(wa.MEMORY) == 0
    finally:
        server._sessions.pop("sid-wa", None)


def test_complete_slash_and_skills_reload_are_bound_to_the_session_cwd(tmp_path, monkeypatch):
    # The '/' popup and /reload-skills ran the registry unbound: the popup never offered a project skill
    # ``command.dispatch`` accepts, and a rescan after that dispatch reported the session's project skills
    # as "Removed" and republished a registry without them.
    from agent import skill_commands

    _two_repo_project_skill_sessions(tmp_path, monkeypatch)
    items = server._methods["complete.slash"]("s", {"text": "/alph", "session_id": "sid-a"})["result"]["items"]
    assert [i["text"] for i in items if i["kind"] == "skill"] == ["alpha-skill"]
    assert server._methods["command.dispatch"]("d", {"name": "alpha-skill", "arg": "", "session_id": "sid-a"})[
        "result"]["type"] == "skill"
    reload = server._methods["skills.reload"]("r", {"session_id": "sid-a"})["result"]
    assert reload["result"]["removed"] == [], reload["output"]
    # The session-bound registry still offers the project skill after the reload
    # (the multi-slot cache keeps each session-identity's view; the launch-env
    # identity outside any session legitimately sees none of them).
    items = server._methods["complete.slash"]("s", {"text": "/alph", "session_id": "sid-a"})["result"]["items"]
    assert [i["text"] for i in items if i["kind"] == "skill"] == ["alpha-skill"], reload["output"]
    # Another session's reload resolves ITS repo, not the launch env.
    other = server._methods["skills.reload"]("r", {"session_id": "sid-b"})["result"]
    assert {i["name"] for i in other["result"]["added"]} == {"beta-skill"}, other["output"]


def test_history_to_messages_types_a_legacy_auto_continue_row():
    # A crash-interrupted turn used to be typed only AFTER it finished, so a
    # turn killed a second time (or any row written before turn-start typing
    # landed) sits in the DB untyped and painted the raw recovery note as a
    # user bubble. The projection recognizes the synthetic note's fixed
    # prefix so those rows still read as a timeline event.
    history = [
        {"role": "user", "content": "keep going"},
        {"role": "user", "content": server._auto_continue_note("keep going")},
    ]

    projected = server._history_to_messages(history)

    assert projected == [
        {"role": "user", "text": "keep going"},
        {
            "role": "user",
            "text": server._auto_continue_note("keep going"),
            "display_kind": "auto_continue",
        },
    ]


def test_history_to_messages_keeps_real_user_bracket_text():
    # Only role=user rows whose text OPENS with the [System: marker sentinel are
    # bookkeeping notices. A genuine user turn that merely mentions the token is
    # a real message and stays visible.
    history = [
        {"role": "user", "content": "why does [System: ...] show up in my chat?"},
        {"role": "assistant", "content": "it should not"},
    ]

    assert server._history_to_messages(history) == [
        {"role": "user", "text": "why does [System: ...] show up in my chat?"},
        {"role": "assistant", "text": "it should not"},
    ]
