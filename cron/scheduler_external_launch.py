"""Cron external-worker lane: launch (gateway side) and payload run (worker side).

Extracted verbatim from ``cron/scheduler.py`` (t_3adfb2f2) so the file stays under its
frozen line cap and so ``cron/worker_main.py`` has a purpose-built entry to import. Two
halves with different processes on purpose:

* ``_launch_external_cron_worker`` runs in the GATEWAY: hand off a claimed execution to a
  restart-safe worker (transient systemd scope, or a direct subprocess where no user D-Bus
  exists), wrapped in the boot pacing gate ``cron/scheduler_launch_pace.py``.
* ``_run_external_worker_payload`` runs in the WORKER after ``cron.worker_main`` boots:
  adopt the durable row, acknowledge, execute through ``_sched.run_one_job``.

Everything scheduler-level resolves through ``_sched`` at CALL time (that is where the
test seams patch), so no module-level import from ``cron.scheduler`` exists here — the
worker imports this module WITHOUT booting the scheduler tree; the tree arrives only when
``_sched`` is first touched, which on the script-only lane is when the payload executes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from cron.worker_bootstrap import WORKER_MARKER

logger = logging.getLogger("cron.scheduler")

# Non-source control knobs the secrets layer understands (registry.py / env_loader.py /
# secrets_cli.py). A secrets key outside these and the per-source sections means the probe
# does not know the shape -> the worker discovers plugins like it always did.
_SECRETS_CONTROL_KEYS = frozenset({"preserve_existing", "profile_alias", "access_token_env"})


def _wait_for_external_cron_worker_body(
    process: subprocess.Popen,
    *,
    execution_id: str,
    stderr_path: Optional[Path] = None,
) -> bool:
    """Preserve ``run_one_job``'s synchronous contract after handoff.

    The worker owns the durable execution and survives this gateway process.
    The caller nevertheless waits while it remains alive so manual/background
    callers do not release their in-process guard or report stale job state.
    A gateway replacement may kill this waiter; it does not kill the scoped
    worker or change its ledger ownership.
    """

    from cron import scheduler as _sched  # late-bound test seams (t_3adfb2f2)
    def _is_terminal() -> bool:
        current = _sched.get_execution(execution_id)
        return bool(current and current.get("status") in _sched._TERMINAL_STATES)

    # The worker commits its terminal row before its process exits, so exit is
    # the correct wakeup.  Each ledger read opens a connection and re-runs
    # schema init; polling it at 50ms for an hours-long agent run is ~72k
    # opens/hour of pure contention with the worker's own writes.
    while True:
        try:
            returncode = process.wait(timeout=1.0)
        except _sched.subprocess.TimeoutExpired:
            if not _is_terminal():
                continue
            # Recovery can win between the timeout and this ledger read. If
            # the worker has since exited, consume its diagnostics below before
            # cleanup; only a still-live terminal worker needs background reaping.
            returncode = process.poll()
            if returncode is None:
                from cron.scheduler_detached_worker import reap_terminal_worker_in_background

                reap_terminal_worker_in_background(process)
                return True
        # The worker can commit its terminal row and exit between the first
        # read and wait(). Re-read the exact attempt before declaring that
        # it died without terminalizing.
        current = _sched.get_execution(execution_id)
        if current and current.get("status") in _sched.FIRER_FINISHED_STATES:
            return True
        # If the adopted worker died without terminalizing, its owner is
        # now provably gone. Recover to ``unknown`` rather than routing the
        # exception through the pre-handoff dispatch-failure path, which
        # would falsely assert that no side effect could have happened.
        #
        # Record the cause THIS waiter observed instead of letting the blanket
        # sweep stamp "Scheduler restarted ...", and then RAISE: the sweep leaves
        # the row terminal, so returning success here made _sched.run_one_job skip
        # mark_job_run entirely and the job's fire claim outlived its lost
        # execution, refusing the next manual fire with "Job is already being
        # fired" (#128509). Raising routes the existing post-handoff bookkeeping
        # instead: retire the claim and report the uncertain run, not a pre-dispatch failure.
        from cron.scheduler_worker_failure import external_worker_exited_reason

        reason = external_worker_exited_reason(returncode)
        if not _sched.terminalize_dead_owner(execution_id, reason=reason):
            _sched.recover_interrupted_executions()
            # A concurrent sweep may have won the unknown transition. Still
            # surface this waiter's exit code and stderr instead of discarding them.
            current = _sched.get_execution(execution_id)
            if current and current.get("status") in _sched.FIRER_FINISHED_STATES:
                return True
        stderr_tail = ""
        if stderr_path is not None:
            from cron.scheduler_diagnostics import external_worker_stderr_tail

            stderr_tail = external_worker_stderr_tail(stderr_path)
        raise RuntimeError(f"{reason}{stderr_tail}")


class _ExternalWorkerPostHandoffError(RuntimeError):
    """The waiter failed after the worker was spawned and may own the execution."""


def _wait_for_external_cron_worker(
    process: subprocess.Popen,
    *,
    execution_id: str,
    job_id: Optional[str] = None,
    handoff_files: tuple[Path, ...] = (),
    stderr_path: Optional[Path] = None,
) -> bool:
    from cron import scheduler as _sched  # late-bound test seams (t_3adfb2f2)
    try:
        return _sched._wait_for_external_cron_worker_body(
            process, execution_id=execution_id, stderr_path=stderr_path
        )
    except Exception as wait_error:
        raise _ExternalWorkerPostHandoffError(str(wait_error)) from wait_error
    finally:
        if job_id is not None:
            _key = _sched._inflight_key(job_id)
            with _sched._running_lock:
                _sched._restart_safe_waiter_job_ids.discard(_key)
                _sched._scope_isolated_job_ids.discard(_key)
        # The execution is terminal or its worker is dead: nobody will read a
        # payload or acknowledgement left behind by a late/unread handoff.
        for stale in handoff_files:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass


def _launch_external_cron_worker(job: dict) -> bool:
    """Launch *job* outside the managed gateway process when required.

    Returns ``False`` outside a managed systemd gateway (in-process path).  In
    managed topology the job always goes to an external worker with the #101940
    ownership handoff: in a transient user scope, or — when no user D-Bus
    session exists and ``cron.require_restart_safe_scope`` is false — as a
    direct subprocess (process separation kept, cgroup isolation lost).

    A fire routed to a profile other than the process's own is multiplexed at THIS boundary too.
    ``run_one_job`` switches the context on in ``_install_fire_secret_scope``, which runs AFTER
    this handoff, so a routed desktop fire on the managed path serialized ``multiplex_active=False``
    and built the worker environment with the launch profile's residue and no scrub (review on
    f5f88d5058). Enable it for exactly this span; the worker then re-establishes it from the payload.
    """

    from cron import scheduler as _sched  # late-bound test seams (t_3adfb2f2)
    execution_id = str(job["execution_id"])
    job_id = str(job["id"])
    handoff_dir = _sched._get_hermes_home() / "cron" / "external-workers"
    payload_path = handoff_dir / f"{execution_id}.json"
    ack_path = handoff_dir / f"{execution_id}.ready"
    # Captured so a worker that dies before its acknowledgement can name the cause (#112729).
    stderr_path = handoff_dir / f"{execution_id}.stderr"
    command = [
        sys.executable,
        "-m",
        # Slim dedicated entry (t_3adfb2f2): the old ``-m cron.scheduler`` boot paid the
        # full package init + runpy re-execution before reading the payload. The
        # ``--external-worker-file`` flag itself is a stable contract: the ops boot sampler
        # (t_5c933c22) keys on it, and the deploy window may run old dispatchers against
        # new workers -- the legacy branch stays functional.
        "cron.worker_main",
        "--external-worker-file",
        str(payload_path),
        "--ack-file",
        str(ack_path),
    ]

    from agent.secret_scope import is_multiplex_active
    from cron.scheduler_authority import (
        external_worker_is_restart_safe, external_worker_work_label, job_executes_in_gateway)
    from cron.scheduler_provider import routed_profile_fire
    from terminal_backends.local import build_subprocess_env, strip_launch_profile_env
    from gateway.systemd_scope import (
        restart_safe_gateway_child_argv,
        scoped_spawn_lost_user_bus,
        systemd_user_bus_env,
    )

    # A fire routed to another profile is multiplexed at this handoff even when the process flag is
    # off (the desktop ticker is not a multiplexer): the payload says so, and the worker env is built
    # under that context so the scrub and the launch-residue strip both apply. The context is set
    # for exactly the env build; nothing else here reads it.
    multiplex_active = is_multiplex_active() or routed_profile_fire()
    try:
        require_restart_safe_scope = bool(
            (_sched.load_config_readonly().get("cron") or {}).get("require_restart_safe_scope", False)
        )
    except Exception:
        require_restart_safe_scope = False
    dispatch = restart_safe_gateway_child_argv(
        command,
        unit_suffix=f"cron-{job_id}-exec-{execution_id}",
        require_restart_safe_scope=require_restart_safe_scope,
    )
    if dispatch.mode == "in_process":
        return False

    if _sched.mark_execution_handoff_pending(execution_id) is None:
        raise RuntimeError(
            "cron execution claim changed before external worker handoff"
        )

    _sched._ensure_cron_dir(handoff_dir)
    try:
        handoff_dir.chmod(0o700)
    except OSError:
        pass
    fd = os.open(payload_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as payload_file:
            json.dump(
                {
                    "job": job,
                    "profile_home": str(_sched._get_hermes_home().resolve()),
                    "multiplex_active": multiplex_active,
                },
                payload_file,
            )
            payload_file.flush()
            os.fsync(payload_file.fileno())
    except BaseException:
        payload_path.unlink(missing_ok=True)
        raise

    profile_home = _sched._get_hermes_home().resolve()
    # Same hydrate -> scope -> (routed) multiplex-context install the in-process fire uses, for exactly
    # the env build; the helper's reset order keeps the context from outliving its scope.
    with _sched._fire_secret_scope():
        # No restore_managed_env here: the worker re-runs load_hermes_dotenv -> _apply_managed_env at
        # import, and strip_launch_profile_env leaves managed keys in place.
        worker_env = strip_launch_profile_env(build_subprocess_env(
            scrub_secrets=multiplex_active,
            inherit_profile_home=True,
            extra={"HERMES_HOME": str(profile_home)},
        ))
    worker_env = systemd_user_bus_env(worker_env)
    # Unattended worker: the gateway sets HERMES_EXEC_ASK at startup (interactive launches set
    # the other two), and an inherited presence var makes every env-fallback consumer in the
    # child (`_is_interactive_cli`, sudo prompting, `check_cronjob_requirements`) believe a
    # human is present to answer (#110932).
    for _presence_var in (
        "HERMES_INTERACTIVE",
        "HERMES_GATEWAY_SESSION",
        "HERMES_EXEC_ASK",
    ):
        worker_env.pop(_presence_var, None)
    # `-m cron.worker_main` has no hermes_cli.main bootstrap; pin this checkout explicitly
    # (PYTHONSAFEPATH / stale editable mapping, #112729), hand the child the committed
    # dependency generation (#122222), and mark it so its own entry runs the PM dependency
    # boot, and apply the single final-env entry's policy (1Password daemon guard,
    # t_7ecb3de3). See cron/scheduler_worker_env.py and cron/worker_bootstrap.py.
    from cron.scheduler_worker_env import finalize_worker_env
    from hermes_cli._startup_fast import project_root_str
    from hermes_cli._subprocess_compat import windows_hide_flags
    repo_root = Path(project_root_str())
    worker_env = finalize_worker_env(worker_env, repo_root)
    worker_env[WORKER_MARKER] = "1"
    handoff = None  # set on the ack paths: the boot window ends at the ack, and the
    # post-handoff wait (the worker's WHOLE run) must not hold a pacing slot.
    # Boot pacing (t_3adfb2f2): at most cron.external_worker_boot_concurrency (default 2)
    # workers may sit inside the boot window [spawn -> ownership ack] at once, and wave
    # waiters take a deterministic per-job offset instead of all hitting the lock together.
    # The slot closes when the ack lands, the worker dies, or the handoff grace expires --
    # never when the job's script finishes. A fire is NEVER stopped by the cap.
    from cron.scheduler_launch_pace import launch_boot_slot

    with launch_boot_slot(job_id):
        try:
            stderr_fd = os.open(stderr_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                process = _sched.subprocess.Popen(
                    dispatch.argv,
                    cwd=str(repo_root),
                    env=worker_env,
                    stdin=_sched.subprocess.DEVNULL,
                    stdout=_sched.subprocess.DEVNULL,
                    stderr=stderr_fd,
                    # detached-spawn: ok — restart-safe cron worker, must survive a gateway restart (#101940)
                    start_new_session=True,
                    creationflags=windows_hide_flags(),
                )
            finally:
                os.close(stderr_fd)
        except BaseException:
            payload_path.unlink(missing_ok=True)
            stderr_path.unlink(missing_ok=True)
            raise

        _sched._note_restart_safe_waiter(
            job_id, restart_safe=external_worker_is_restart_safe(job, dispatch.mode))

        # Same window the dead-owner recovery ledger grants a pending handoff: a cold
        # worker start (imports + secret hydration) measures ~10-12s in the field, and
        # a dispatch deadline shorter than the adoption grace made the two guards
        # around one handoff disagree.
        deadline = _sched.time.monotonic() + _sched.HANDOFF_ADOPTION_GRACE_SECONDS
        while _sched.time.monotonic() < deadline:
            if ack_path.exists():
                try:
                    acknowledgement = json.loads(ack_path.read_text(encoding="utf-8-sig"))
                except Exception:
                    logger.exception(
                        "Cron external worker %s published an unreadable acknowledgement; "
                        "treating handoff as ownership-uncertain",
                        execution_id,
                    )
                    handoff = (
                        process,
                        {'execution_id': execution_id, 'job_id': job_id,
                         'handoff_files': (payload_path, stderr_path), 'stderr_path': stderr_path},
                    )
                    break
                finally:
                    ack_path.unlink(missing_ok=True)
                if (
                    not isinstance(acknowledgement, dict)
                    or acknowledgement.get("execution_id") != execution_id
                ):
                    logger.error(
                        "Cron external worker acknowledgement mismatch for %s; "
                        "treating handoff as ownership-uncertain",
                        execution_id,
                    )
                    handoff = (
                        process,
                        {'execution_id': execution_id, 'job_id': job_id,
                         'handoff_files': (payload_path, stderr_path), 'stderr_path': stderr_path},
                    )
                    break
                logger.info(
                    "Cron job '%s' handed to external worker pid=%s execution=%s dispatch=%s work=%s",
                    job_id,
                    acknowledgement.get("pid"),
                    execution_id,
                    dispatch.mode,
                    external_worker_work_label(job),
                )
                _sched._record_external_cron_worker(
                    job_id,
                    acknowledgement.get("pid") or process.pid,
                    scope_isolated=dispatch.mode == "scoped",
                    executes_in_worker=not job_executes_in_gateway(job),
                )
                handoff = (
                    process,
                    {'execution_id': execution_id, 'job_id': job_id,
                     'handoff_files': (payload_path, stderr_path), 'stderr_path': stderr_path},
                )
                break
            returncode = process.poll()
            if returncode is not None:
                with _sched._running_lock:
                    _sched._restart_safe_waiter_job_ids.discard(_sched._inflight_key(job_id))
                payload_path.unlink(missing_ok=True)
                from cron.scheduler_diagnostics import external_worker_stderr_tail
                stderr_tail = external_worker_stderr_tail(stderr_path)
                stderr_path.unlink(missing_ok=True)
                if dispatch.mode == "scoped" and scoped_spawn_lost_user_bus(worker_env):
                    # systemd-run itself failed before any worker ran, so the captured stderr
                    # holds nothing useful: name the cause, not the exit code.
                    raise RuntimeError(
                        "restart-safe systemd scope could not be created: the user D-Bus session at "
                        f"/run/user/{os.getuid()}/bus disappeared after the gateway started. On a "  # windows-footgun: ok — scoped dispatch exists only on Linux
                        "system-level service install, run `sudo loginctl enable-linger <gateway-user>`; "
                        "the next fire dispatches without scope isolation."
                    )
                raise RuntimeError(
                    f"cron external worker exited before ownership acknowledgement "
                    f"(exit {returncode}){stderr_tail}"
                )
            _sched.time.sleep(0.05)

    if handoff is None:
            # The child may have adopted the durable row just before publishing its
            # acknowledgement.  Never fall back to in-process execution on an uncertain
            # handoff: that could duplicate side effects.  The execution owner/dead-owner
            # recovery ledger remains the authority.
            logger.warning(
                "Cron external worker for job '%s' did not acknowledge within %.0fs; "
                "leaving the durable execution claim untouched",
                job_id,
                _sched.HANDOFF_ADOPTION_GRACE_SECONDS,
            )
            return _sched._wait_for_external_cron_worker(
                process,
                execution_id=execution_id,
                job_id=job_id,
                handoff_files=(payload_path, ack_path, stderr_path),
                stderr_path=stderr_path,
            )

    if handoff is not None:
        # The acknowledgement ended the boot window: release the pacing slot first, then
        # wait the worker's full run outside it.
        return _sched._wait_for_external_cron_worker(handoff[0], **handoff[1])


def _plugin_secret_source_expected(profile_home) -> bool:
    """True when the profile's config enables a secret source the builtin registry cannot
    answer — those only exist once plugins registered them (#121929), so this fire needs
    plugin discovery. A profile with no ``secrets:`` config (the watchdog fleet) hydrates
    nothing from plugins and skips the ~2.3 CPU-s discovery boot (t_3adfb2f2). Any read or
    registry anomaly fails OPEN: discovery then runs exactly like before.
    """
    try:
        from hermes_cli.env_loader import _load_secrets_config
        from agent.secret_sources.registry import get_source

        secrets_cfg = _load_secrets_config(profile_home)
        if not secrets_cfg:
            return False
        # Every name that could select a source must resolve against the builtin-only
        # registry, or a plugin must register it first: ``secrets.sources`` entries AND
        # per-source sections (the registry enables a REGISTERED source from its section's
        # ``enabled:`` alone, so a plugin section enables exactly when plugins load).
        # Anything outside the known control keys fails OPEN -> discovery as before.
        for key, value in secrets_cfg.items():
            if key == "sources":
                if not isinstance(value, (list, tuple, set)):
                    return True
                if any(not isinstance(e, str) or get_source(e) is None for e in value):
                    return True
            elif isinstance(value, dict):
                if get_source(key) is None:
                    return True
            elif key not in _SECRETS_CONTROL_KEYS:
                return True
        return False
    except Exception:
        logger.debug("cron worker secret-source discovery probe failed; discovering anyway", exc_info=True)
        return True


def _run_external_worker_payload(payload_path: Path, ack_path: Path) -> bool:
    """Adopt and execute one gateway-dispatched cron payload.

    The execution row is created by the gateway before spawn, then transferred
    here before the ready acknowledgement is published.  No side effect runs
    unless that durable ownership transfer succeeds.
    """

    from cron import scheduler as _sched  # late-bound test seams (t_3adfb2f2)
    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8-sig"))
        job = payload["job"]
        profile_home = Path(payload["profile_home"]).resolve()
        execution_id = str(job["execution_id"])
    except Exception:
        logger.exception("Cron external worker could not load payload %s", payload_path)
        return False
    finally:
        try:
            payload_path.unlink(missing_ok=True)
        except OSError:
            pass

    from agent.secret_scope import (
        build_profile_secret_scope,
        is_multiplex_active,
        reset_secret_scope,
        set_multiplex_active,
        set_secret_scope,
    )
    from cron.scheduler_adoption import adopt_with_retry
    from cron.fire_claim_loss import adopt_worker_fire_claim
    from hermes_cli.env_loader import hydrate_profile_secret_sources
    from hermes_constants import (
        reset_hermes_home_override,
        set_hermes_home_override,
    )

    previous_multiplex = is_multiplex_active()
    home_token = secret_token = None
    try:
        home_token = set_hermes_home_override(profile_home)
        multiplex_active = bool(payload.get("multiplex_active", False))
        set_multiplex_active(multiplex_active)
        # Plugin secret sources (``ctx.register_secret_source()``) only exist after plugin
        # discovery; this process starts with the builtin registry alone, so hydrating without it
        # silently dropped every plugin-sourced credential (#121929). Runs under the home override
        # so a multiplexed worker loads the OWNING profile's plugins, not the launch profile's.
        # t_3adfb2f2: discovery costs ~2.3 CPU-s per fire and can hydrate nothing that the
        # profile's ``secrets.sources`` does not name — it runs exactly when a configured
        # source is not one the builtin registry can answer (plus delivery self-heals:
        # gateway/outbound/send.py discovers on demand on the plugin-sender paths).
        if _plugin_secret_source_expected(profile_home):
            from hermes_cli.plugins import discover_plugins

            discover_plugins()
        hydrate_profile_secret_sources(profile_home)
        secret_token = set_secret_scope(build_profile_secret_scope(profile_home), profile_home=str(profile_home))
        # This process never ran gateway startup, so the OWNING profile's ``hooks:`` block (shell
        # hooks + ``hooks.outbound``) was never registered and cron sessions silently lost it
        # (#131764). Same helper the gateway uses per profile, reached through the lean
        # ``agent.config_hooks`` module instead of the gateway startup monolith (t_3adfb2f2);
        # it must run inside the secret scope because ``secret_env`` targets resolve through
        # ``get_secret`` (raises unscoped under multiplex).
        from agent.config_hooks import register_config_hooks

        register_config_hooks(
            "Cron external worker: config hook registration failed", level=logging.WARNING)
        with _sched.use_cron_store(profile_home):
            if adopt_with_retry(execution_id) is None:
                logger.error(
                    "Cron external worker refused execution %s: durable ownership "
                    "could not be established",
                    execution_id,
                )
                return False
            try:
                ack_path.parent.mkdir(parents=True, exist_ok=True)
                # Publish via write-to-temp + atomic rename. Writing ack_path in place
                # (the old approach) let O_CREAT make the empty file visible to the
                # scheduler's exists()-then-read polling loop before the JSON body was
                # written, occasionally handing it a 0-byte file and a JSONDecodeError.
                # os.replace() is a single atomic syscall on the same filesystem, so
                # readers only ever see the file fully absent or fully written.
                ack_tmp_path = ack_path.with_name(f"{ack_path.name}.tmp{os.getpid()}")
                fd = os.open(ack_tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as ack_file:
                        json.dump({"pid": os.getpid(), "execution_id": execution_id}, ack_file)
                        ack_file.flush()
                        os.fsync(ack_file.fileno())
                    os.replace(ack_tmp_path, ack_path)
                except BaseException:
                    ack_tmp_path.unlink(missing_ok=True)
                    raise
            except Exception:
                logger.exception(
                    "Cron external worker could not publish ready acknowledgement for %s",
                    execution_id,
                )
                return False
            # After the ack: a refusal settles the row, and the acknowledged waiter sees it finished.
            if not adopt_worker_fire_claim(job, execution_id):
                return False
            old_external_execution = os.environ.get("_HERMES_CRON_EXTERNAL_WORKER")
            os.environ["_HERMES_CRON_EXTERNAL_WORKER"] = execution_id
            try:
                completed = _sched.run_one_job(job, adapters=None, loop=None, verbose=False)
                # Successful return: the worker recorded its outcome. If it raises,
                # retain fd 2's pathname until the waiter consumes the traceback.
                with contextlib.suppress(OSError):
                    ack_path.with_suffix(".stderr").unlink(missing_ok=True)
                return completed
            finally:
                if old_external_execution is None:
                    os.environ.pop("_HERMES_CRON_EXTERNAL_WORKER", None)
                else:
                    os.environ["_HERMES_CRON_EXTERNAL_WORKER"] = old_external_execution
    finally:
        if secret_token is not None:
            reset_secret_scope(secret_token)
        set_multiplex_active(previous_multiplex)
        if home_token is not None:
            reset_hermes_home_override(home_token)
