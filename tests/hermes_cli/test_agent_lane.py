"""Advisory agent-actor lane gate (R3, card t_5f8a6102).

Two layers, tested separately:
1. The classifier + refusal helper (``hermes_cli.agent_lane``): agent-session
   env -> refuse; cron and human -> pass. Advisory, not security.
2. The per-verb wiring at the parser registration sites: every install-mutating
   verb refuses under an agent actor and passes humans through, while the
   read-only shapes of the same verb stay open to agents.

Tests drive the REAL parser builders with a sentinel handler (the same seam
main.py:3328 dispatches through), so a reverted wrapper registration reddens
these tests, not just the unit layer.
"""

import argparse

import pytest

from hermes_cli import agent_lane
from hermes_cli.agent_lane import (
    agent_actor_detected,
    detect_actor,
    refuse_if_agent_actor,
)
from hermes_cli.subcommands.config import build_config_parser
from hermes_cli.subcommands.gateway import build_gateway_parser
from hermes_cli.subcommands.plugins import build_plugins_parser
from hermes_cli.subcommands.skills import build_skills_parser
from hermes_cli.subcommands.update import build_update_parser

_SENTINEL_RC = 42

# Every env var the classifier reads; a test home clears all of them first.
_ALL_ACTOR_VARS = (
    "HERMES_KANBAN_TASK",
    "HERMES_SESSION_ID",
    "HERMES_SESSION_PLATFORM",
    "HERMES_SESSION_SOURCE",
    "HERMES_CRON_JOB_ID",
)


@pytest.fixture
def human_env(monkeypatch):
    for var in _ALL_ACTOR_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def _as_agent(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test1234")


class _Sentinel:
    def __init__(self):
        self.calls = 0

    def __call__(self, args):
        self.calls += 1
        return _SENTINEL_RC


def _dispatch(build, argv, **handler_kwargs):
    """Build the real subparser with sentinel handlers and run args.func."""
    parser = argparse.ArgumentParser(prog="hermes")
    subparsers = parser.add_subparsers(dest="command")
    build(subparsers, **handler_kwargs)
    return parser.parse_args(argv)


def _update_args(argv, sentinel=None):
    sentinel = sentinel or _Sentinel()
    return _dispatch(build_update_parser, argv, cmd_update=sentinel), sentinel


def _plugins_args(argv, sentinel=None):
    sentinel = sentinel or _Sentinel()
    return _dispatch(build_plugins_parser, argv, cmd_plugins=sentinel), sentinel


def _skills_args(argv, sentinel=None):
    sentinel = sentinel or _Sentinel()
    return _dispatch(build_skills_parser, argv, cmd_skills=sentinel), sentinel


def _config_args(argv, sentinel=None):
    sentinel = sentinel or _Sentinel()
    return _dispatch(build_config_parser, argv, cmd_config=sentinel), sentinel


def _gateway_args(argv, sentinel=None):
    sentinel = sentinel or _Sentinel()
    args = _dispatch(
        build_gateway_parser,
        argv,
        cmd_gateway=sentinel,
        cmd_proxy=_Sentinel(),
        cmd_gateway_enroll=_Sentinel(),
    )
    return args, sentinel


# ── classifier (R0's rules verbatim) ─────────────────────────────────────────


def test_kanban_task_marks_agent(human_env):
    human_env.setenv("HERMES_KANBAN_TASK", "t_5f8a6102")
    assert detect_actor() == ("agent", "env:HERMES_KANBAN_TASK")
    assert agent_actor_detected() is True


def test_session_id_and_platform_mark_agent(human_env):
    human_env.setenv("HERMES_SESSION_ID", "sess-1")
    assert agent_actor_detected() is True
    human_env.delenv("HERMES_SESSION_ID")
    human_env.setenv("HERMES_SESSION_PLATFORM", "matrix")
    assert agent_actor_detected() is True


def test_blank_agent_vars_do_not_count(human_env):
    human_env.setenv("HERMES_KANBAN_TASK", "   ")
    assert detect_actor() == ("human", "no agent/cron session env")


def test_cron_wins_over_agent_and_is_not_agent(human_env):
    human_env.setenv("HERMES_CRON_JOB_ID", "job-9")
    human_env.setenv("HERMES_KANBAN_TASK", "t_5f8a6102")
    assert detect_actor() == ("cron", "cron session env")
    assert agent_actor_detected() is False


def test_cron_via_session_source(human_env):
    human_env.setenv("HERMES_SESSION_SOURCE", " Cron ")
    assert detect_actor() == ("cron", "cron session env")


def test_human_default(human_env):
    assert detect_actor() == ("human", "no agent/cron session env")
    assert agent_actor_detected() is False


# ── refusal helper ────────────────────────────────────────────────────────────


def test_refusal_names_allowed_path_and_exits_1(human_env, capsys):
    human_env.setenv("HERMES_KANBAN_TASK", "t_x")
    rc = refuse_if_agent_actor("hermes update")
    assert rc == 1
    err = capsys.readouterr().err
    assert "hermes update: refused" in err
    assert "file a deploy request; a human or ops runs it" in err


def test_human_and_cron_pass_the_helper(human_env, capsys):
    assert refuse_if_agent_actor("hermes update") is None
    human_env.setenv("HERMES_CRON_JOB_ID", "job-9")
    assert refuse_if_agent_actor("hermes update") is None
    assert capsys.readouterr().err == ""


# ── per-verb wiring: mutating forms refuse under an agent ────────────────────

MUTATING_CASES = [
    (_update_args, ["update"]),
    (_update_args, ["update", "--no-gateway-restart"]),
    (_plugins_args, ["plugins", "install", "some/plugin"]),
    (_plugins_args, ["plugins", "update", "some-plugin"]),
    (_plugins_args, ["plugins", "remove", "some-plugin"]),
    (_plugins_args, ["plugins", "uninstall", "some-plugin"]),  # alias normalizes
    (_skills_args, ["skills", "install", "some/tap@skill"]),
    (_skills_args, ["skills", "trust"]),
    (_skills_args, ["skills", "untrust"]),
    (_skills_args, ["skills", "update"]),
    (_skills_args, ["skills", "uninstall", "old-skill"]),
    (_skills_args, ["skills", "reset", "my-skill", "--restore"]),
    (_skills_args, ["skills", "opt-out"]),
    (_skills_args, ["skills", "opt-in"]),
    (_skills_args, ["skills", "repair-official", "all", "--restore"]),
    (_skills_args, ["skills", "snapshot", "import", "file.json"]),
    (_skills_args, ["skills", "tap", "add", "owner/repo"]),
    (_config_args, ["config", "set", "model", "gpt"]),
    (_config_args, ["config", "unset", "model"]),
    (_gateway_args, ["gateway", "migrate"]),
    (_gateway_args, ["gateway", "migrate", "-y"]),
    (_gateway_args, ["gateway", "migrate", "--backends", "--apply"]),
    (
        _gateway_args,
        ["gateway", "migrate", "--backends", "--apply", "--force-interrupt"],
    ),
    (_gateway_args, ["gateway", "migrate", "--backends", "--restore"]),
]

READ_ONLY_CASES = [
    (_update_args, ["update", "--check"]),
    (_update_args, ["update", "--plan"]),
    (_update_args, ["update", "--gateway"]),  # /update chat surface: gateway context
    (_plugins_args, ["plugins", "list"]),
    (_plugins_args, ["plugins", "check-updates"]),
    (_skills_args, ["skills", "list"]),
    (_skills_args, ["skills", "reset", "my-skill"]),  # no --restore
    (_skills_args, ["skills", "repair-official", "all"]),  # no --restore
    (_skills_args, ["skills", "snapshot", "export", "-"]),
    (_skills_args, ["skills", "tap", "list"]),
    (_config_args, ["config", "show"]),
    (_config_args, ["config", "get", "model"]),
    (_gateway_args, ["gateway", "migrate", "--dry-run"]),
    (_gateway_args, ["gateway", "migrate", "--backends"]),  # report only
    (_gateway_args, ["gateway", "migrate", "--backends", "--status"]),
    (_gateway_args, ["gateway", "status"]),
]


@pytest.mark.parametrize(
    "builder,argv", MUTATING_CASES, ids=["+".join(a) for _, a in MUTATING_CASES]
)
def test_mutating_verb_refuses_agent(builder, argv, human_env, capsys):
    _as_agent(human_env)
    args, sentinel = builder(argv)
    rc = args.func(args)
    assert rc == 1
    assert sentinel.calls == 0
    err = capsys.readouterr().err
    assert "refused" in err
    assert "file a deploy request; a human or ops runs it" in err


@pytest.mark.parametrize(
    "builder,argv", READ_ONLY_CASES, ids=["+".join(a) for _, a in READ_ONLY_CASES]
)
def test_read_only_forms_pass_agents_through(builder, argv, human_env, capsys):
    _as_agent(human_env)
    args, sentinel = builder(argv)
    rc = args.func(args)
    assert rc == _SENTINEL_RC
    assert sentinel.calls == 1
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "builder,argv", MUTATING_CASES, ids=["+".join(a) for _, a in MUTATING_CASES]
)
def test_mutating_verb_passes_human_through(builder, argv, human_env):
    args, sentinel = builder(argv)
    rc = args.func(args)
    assert rc == _SENTINEL_RC
    assert sentinel.calls == 1


@pytest.mark.parametrize(
    "builder,argv", MUTATING_CASES, ids=["+".join(a) for _, a in MUTATING_CASES]
)
def test_mutating_verb_passes_cron_through(builder, argv, human_env):
    # Cron is its own actor; this card's refusal covers the AGENT lane only.
    human_env.setenv("HERMES_CRON_JOB_ID", "job-9")
    args, sentinel = builder(argv)
    rc = args.func(args)
    assert rc == _SENTINEL_RC
    assert sentinel.calls == 1


def test_verb_names_are_specific_in_refusal(human_env, capsys):
    _as_agent(human_env)
    args, _sentinel = _config_args(["config", "set", "model", "gpt"])
    assert args.func(args) == 1
    assert "hermes config set|unset: refused" in capsys.readouterr().err


def test_wrapper_is_transparent_for_readonly_no_env(human_env):
    # A guard-free handler keeps its identity for introspection (functools.wraps).
    def handler(args):
        return 0

    wrapped = agent_lane.guarded_install_verb("x")(handler)
    assert wrapped.__name__ == "handler"
    assert wrapped.__wrapped__ is handler
