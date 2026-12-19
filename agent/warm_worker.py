"""Warm spare: a profile-bound, fully-imported managed worker waiting for its one and only session.

Spawned by ``gateway/session_worker_pool`` (t_28a431d3, Evan's ruling 2026-12-12) with the same
bare ``sys.executable -m`` shape as a cold managed worker, so a session can start from a process
that already paid interpreter start, ``hermes_bootstrap`` and the plugin/tool import cost.

Doctrine (non-negotiable): a spare binds exactly one profile at spawn, serves exactly one
session, and dies after it. It is NEVER re-bound — to another profile, another config, or a
second session. The owner only hands a spare a session whose frozen config equals the binding
byte-for-byte in content (checked on the owner's side before the frame is sent, and re-checked
here); on any drift the spare is discarded by the owner and cold-spawns instead, and if a
mismatched frame ever reaches this process anyway, the process exits without running it.

Speaks ``agent.managed_worker``'s frame grammar on the reserved stdout, with two owner->worker
control frames added before any assignment — ``warm-init`` (the profile binding) and
``warm-quit`` (clean drain; the exit-130 class must not come back) — plus one new
worker->owner frame, ``warm-ready``. After a bootstrap frame the turn is managed_worker's
``execute`` verbatim: identical turn semantics, identical settlement, identical one-shot exit.
"""
# Spawned as a bare ``sys.executable -m``: like the cold worker, hermes_bootstrap must be the
# first import so the committed PM environment is selected before anything else loads.
try:
    import hermes_bootstrap
except ModuleNotFoundError as exc:
    if exc.name != "hermes_bootstrap" and not "hermes_bootstrap".startswith(f"{exc.name}."):
        raise

import hashlib
import importlib
import json
import logging
import os
from pathlib import Path
import sys

from agent import managed_worker

logger = logging.getLogger("agent.warm_worker")

WARM_INIT_FIELDS = {"type", "home", "config_json"}

# The modules on execute()'s pre-``ready`` path, warmed while the spare waits. This is exactly
# what a cold worker imports after binding its config (agent.runtime_session_store,
# hermes_scope, gateway.session_policy/_kanban/_worker_construct/_ingress_media, tools.approval,
# run_agent -> model_tools -> discover_plugins); importing them here changes nothing about
# WHEN the code runs relative to the binding — the binding (warm-init) precedes every one of
# them, as bind_worker_policy precedes them in the cold path. What the warm path cannot skip
# is skipped nowhere: MCP discovery (session toolset-dependent) still runs at take, per turn.
_PREIMPORTS = (
    "hermes_scope",
    "agent.runtime_session_store",
    "gateway.session_policy",
    "gateway.session_kanban",
    "gateway.session_worker_construct",
    "gateway.session_ingress_media",
    "tools.approval",
    "tools.approval_context",
    "tools.mcp_tool_discovery",
    "agent.memory_provider",
    "agent.title_generator",
    "run_agent",
)


def config_sha(config: dict) -> str:
    """Canonical identity of a config: JSON object equality via sorted-key serialization, so
    key order (which no config consumer reads as semantics) never rejects a matching pair.
    The owner compares this digest between the warm binding and the session's frozen frame."""
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def preimport() -> float:
    """Import the pre-ready modules, logging each leg to stderr (the pool drains it into the
    profile's managed-worker log). Import errors are fatal to the spare, as they would be for
    a cold worker booting against the same config."""
    seconds_total = 0.0
    for name in _PREIMPORTS:
        started = _perf()
        try:
            importlib.import_module(name)
        except BaseException:
            logger.exception("warm spare preimport %s failed; exiting instead of limping", name)
            raise
        leg = _perf() - started
        seconds_total += leg
        logger.info("warm preimport %s %.2fs", name, leg)
    return seconds_total


def _perf() -> float:
    import time
    return time.perf_counter()


def _read_warm_init(argv_home: str) -> dict:
    """The binding frame: ``{'type':'warm-init','home':<abs path>,'config_json':<str>}``.
    The home must equal the one this process was spawned for (argv) and, when the pool
    exported one (``_worker_env`` sets HERMES_HOME for routed/multiplex homes), the bound
    environment home too: a mismatch is the cross-profile class and is fatal here, not
    negotiable. Stronger than the cold path, which never compares its spawn env."""
    frame = managed_worker.read_frame(sys.stdin.buffer)
    if set(frame) != WARM_INIT_FIELDS or frame["type"] != "warm-init":
        raise ValueError("invalid_warm_init_frame")
    home = Path(frame["home"])
    env_home = os.environ.get("HERMES_HOME")
    if (not home.is_absolute() or str(home) != str(Path(argv_home))
            or (env_home is not None and Path(env_home) != home)):
        raise RuntimeError("warm_init_home_mismatch")
    config = json.loads(frame["config_json"])
    if not isinstance(config, dict):
        raise ValueError("invalid_warm_init_frame")
    return frame


def _bind_warm(frame: dict) -> str:
    """Bind the profile's config process-wide (before any runtime import, exactly like the
    cold path's bind_worker_policy) and return its canonical digest. Ordinary binding only:
    a bypass (safe / ignore-user-config) session is never served by a warm spare."""
    managed_worker.bind_worker_policy({"policy": {"config_json": frame["config_json"]},
                                       "safe_mode": False, "ignore_user_config": False})
    return config_sha(json.loads(frame["config_json"]))


def _wait_for_assignment(channel):
    """Idle loop: consume control frames until the one assignment lands. stdin EOF means the
    owner is gone (shutdown, discard, or a hard gateway death that closed the pipe) — an idle
    spare owes nobody a frame: exit clean, never signal-killed, never exit 130."""
    while True:
        try:
            frame = managed_worker.read_frame(sys.stdin.buffer)
        except EOFError:
            logger.info("warm spare: owner pipe closed while idle; exiting clean")
            return None
        kind = frame.get("type")
        if kind == "warm-quit":
            return None
        if kind == "warm-ping":
            channel.send("warm-pong", pid=os.getpid())
            continue
        return frame


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "--home":
        print("usage: python -m agent.warm_worker --home <profile home>", file=sys.stderr)
        return 2
    channel = managed_worker.WorkerChannel(os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0))  # windows-footgun: ok — binary frames
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    # This process's own stderr only, never the channel (same rule as the cold worker): the
    # pool drains it into the profile's managed-worker log. The channel never carries logs.
    if not logger.handlers:
        logger.addHandler(logging.StreamHandler(sys.stderr))
    logger.propagate = False
    try:
        channel.send("hello", **managed_worker.hello())
        binding = _read_warm_init(sys.argv[2])
        sha = _bind_warm(binding)
        imports_s = preimport()
        channel.send("warm-ready", pid=os.getpid(), config_sha=sha, imports_s=round(imports_s, 2))
        frame = _wait_for_assignment(channel)
        if frame is None:
            return 0
        assignment = managed_worker.validate_bootstrap(frame)
        if (assignment["safe_mode"] or assignment["ignore_user_config"]
                or config_sha(json.loads(assignment["policy"]["config_json"])) != sha):
            # The owner is expected to have compared before sending; arriving here means the
            # two sides disagreed after the check or a new caller skipped it. A spare that
            # would need to re-bind exits. Same death path as any failed cold assignment.
            raise RuntimeError("warm_spare_rebinding_refused")
        managed_worker.execute(assignment, channel)
    except Exception as exc:
        logger.exception("warm worker failed")
        reason, code = managed_worker.death_frame(exc)
        channel.send("error", reason=reason)
        return code
    finally:
        channel.stream.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
