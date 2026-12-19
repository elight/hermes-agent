"""Cancellation-safe handoff of a managed subprocess acquired off the owner loop."""
import asyncio
import os
import threading
import uuid


def scoped_session_command(command, unit_mid):
    """Place a session-side spawn (warm spare, cold managed worker) in its own weighted
    ``hermes-worker-*`` scope (t_7ecb3de3): the session's sidecar tree — MCP node
    servers, chrome, pyright — leaves the gateway service's cgroup with it, so the
    gateway's CPUWeight actually protects the event loop from them.

    Returns ``(argv, unit_name)``. ``argv`` is the systemd-run wrapper when
    ``scoped``, the bare command when the host ``degraded`` (no user bus — today's
    behaviour) or is no supervised gateway at all (``in_process``); ``unit_name`` is
    the future unit to register with ``gateway.worker_scope_reaper`` only when
    scoped (``None`` otherwise). ``unit_mid`` names the shape for the journal
    (``<profile>-warm`` / ``s``); the gateway pid rides in every session unit name so
    a crashed generation's leftovers are identifiable — and live foreign gateways
    (a disposable serve on the same user) are untouchable.
    """
    from tools.process_registry import restart_safe_gateway_child_argv
    from tools.process_registry_cgroup import scope_unit_name

    unit_suffix = f"session-g{os.getpid()}-{unit_mid}-{uuid.uuid4().hex[:12]}"
    dispatch = restart_safe_gateway_child_argv(command, unit_suffix=unit_suffix,
                                               require_restart_safe_scope=False)
    unit = scope_unit_name(unit_suffix) if dispatch.mode == "scoped" else None
    return dispatch.argv, unit


def register_scoped_process(unit, process):
    """Tell the idle-scope reaper this gateway owns ``unit`` while ``process`` lives;
    a no-op when the spawn was not scoped (``unit is None``)."""
    if unit is None:
        return
    from gateway.worker_scope_reaper import register_owned_scope

    register_owned_scope(unit, lambda: process.poll() is None)


async def acquire_process(spawn, *args, **kwargs):
    from gateway.session_managed_worker import ManagedWorker
    lock = threading.Lock()
    state = {'cancelled': False, 'process': None}

    def create():
        process = spawn(*args, **kwargs)
        with lock:
            cancelled = state['cancelled']
            if not cancelled:
                state['process'] = process
        if cancelled:
            ManagedWorker(process).close()
        return process

    pending = asyncio.create_task(asyncio.to_thread(create))
    try:
        process = await asyncio.shield(pending)
        with lock:
            state['process'] = None
        return process
    except asyncio.CancelledError:
        with lock:
            state['cancelled'] = True
            process = state['process']
            state['process'] = None
        if process is not None:
            await asyncio.to_thread(ManagedWorker(process).close)
        # If creation still runs, its thread owns cleanup; consume an eventual spawn exception.
        pending.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
        raise
