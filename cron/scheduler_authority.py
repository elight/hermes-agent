"""Transport-only cron execution; output/delivery remain with the firing scheduler.

The gateway documents ``storage_unavailable`` as the one refusal reason its clients are
expected to retry (``gateway/session_controls.py``: "Clients retry on ``storage_unavailable``
... a retrying client must not flood the log" — the gateway rate-limits its own log for
exactly this client). ``submit_fire`` honours that contract: a fire the owner refused for
state-store contention and that ``recover`` proves was never admitted (zero API calls, zero
side effects) is re-submitted after a short backoff instead of burning the occurrence
(kanban t_6798e77f, Dec 6 post-reboot stampede). An exhausted backoff hands the fire to the
cross-run ladder (``cron/unreachable_retry.py``) rather than consuming the schedule.
"""
import asyncio
import hashlib
import json
import logging
import sqlite3
import uuid

logger = logging.getLogger(__name__)

# In-run backoff between re-submits of a fire the owner refused with the retryable
# storage reason. Sized against the Dec 6 incident (t_6798e77f): the gateway died
# 13:45Z, and boot recovery (deferred ``state_db_integrity`` ok at 17:38:37Z, then
# ``kanban dispatcher spawned=8`` at 17:39:34Z) held the state.db writer for minutes
# while the scheduler's catch-up stampede re-claimed every overdue job. Contentions
# shorter than this ladder resolve in-run; longer ones fall through to the cross-run
# 5/15/30-minute ladder, which needs the fire booked as an unreachable failure first.
SUBMIT_RETRY_DELAYS_SECONDS = (15, 30, 60)


class CronExecutionUnknown(RuntimeError):
    """The owner may have accepted this fire; never book it as failed or re-fire."""


def retryable_storage_refusal(exc) -> bool:
    """True when the owner refused for state-store contention — the one refusal reason
    the gateway documents as client-retryable (``gateway/session_controls.py``).

    A remote refusal arrives as ``GatewayRPCError('storage_unavailable')`` (wire code
    5001, raised at ``persistence/sqlite/_state/write.py`` ``WriterMutexTimeout``). An
    in-process owner raises the storage error itself: ``WriterMutexTimeout`` subclasses
    ``sqlite3.Error``, the store raises ``STORE_FAILURES``, and a store refusal is an
    ``AuthorityRefusal`` whose ``reason`` is ``storage_unavailable``."""
    from persistence.core.errors import STORE_FAILURES
    from hermes_cli.gateway_client import GatewayRPCError
    if isinstance(exc, GatewayRPCError):
        return str(exc) == 'storage_unavailable'
    if getattr(exc, 'reason', None) == 'storage_unavailable':
        return True
    return isinstance(exc, (sqlite3.Error, *STORE_FAILURES))


def storage_retry_enabled(cfg=None) -> bool:
    """``cron.retry_storage_refusal`` — default ON (spend-neutral: only fires when the
    owner definitively never admitted the fire; same convention as ``cron.retry_unreachable``)."""
    if cfg is None:
        try:
            from hermes_cli.config import load_config

            cfg = load_config() or {}
        except Exception as exc:  # health: allow BLE001 -- config unreadable keeps the reliability default, as cron.unreachable_retry.retry_enabled
            logger.debug('storage-retry config read failed: %s', exc)
            return True
    cron_cfg = (cfg or {}).get('cron')
    if not isinstance(cron_cfg, dict):
        return True
    return cron_cfg.get('retry_storage_refusal') is not False


async def _retry_sleep(delay: float) -> None:
    """Test seam for the backoff wait (mirrors ``cron.engine_wake``'s injected ``sleep``)."""
    await asyncio.sleep(delay)


async def _await_storage_backoff(job_id, refusals: int) -> bool:
    """Wait the next rung of the submit backoff ladder; False when it is exhausted or off.

    The gateway rate-limits its own storage-refusal log for retrying clients, so a
    re-submit costs wall time on this fire, not a log flood."""
    if not storage_retry_enabled() or refusals >= len(SUBMIT_RETRY_DELAYS_SECONDS):
        return False
    delay = SUBMIT_RETRY_DELAYS_SECONDS[refusals]
    logger.info("Job '%s': owner refused submit with the retryable storage reason — "
                're-submitting in %ds (in-run retry %d/%d)',
                job_id, delay, refusals + 1, len(SUBMIT_RETRY_DELAYS_SECONDS))
    await _retry_sleep(delay)
    return True


async def submit_fire(call, params, record, job, owner, save):
    """Submit one fire; return ``(receipt, None)``, the booked ``(None, result)``, or raise.

    A returned owner exception is definite; a transport disconnect is not — only the
    definite path verifies absence via ``recover`` and may re-submit. Even an owner error
    after commit must retain the admitted identity, so an error whose absence cannot be
    verified propagates (the firer's journal turns it into ``CronExecutionUnknown``).

    A storage refusal whose ``recover`` verdict is ``missing`` is a definite
    non-admission: zero API calls, zero side effects, so re-submitting the identical
    params cannot double anything. After the in-run ladder is exhausted the refusal
    books as today's failure, but flagged ``_model_unreachable`` so the same tail that
    arms the Cowork 5/15/30-minute re-run (``cron/unreachable_retry.py``) re-arms this
    occurrence instead of letting the schedule consume it."""
    refusals = 0
    while True:
        try:
            return await call('submit', params), None
        except Exception as exc:  # health: allow BLE001 -- classification must see every error shape the RPC channel or owner can raise (moved boundary, verbatim from observe()); narrowing the tuple would reclassify unexpected errors away from the recover check
            from hermes_cli.gateway_client import GatewayRPCError
            from storage_user_copy import error_type_name
            # A returned owner exception is definite; a transport disconnect is not. Even an
            # owner error after commit must retain the admitted identity, so verify its absence.
            if owner is None and not isinstance(exc, GatewayRPCError):
                raise
            state = await call('recover', params)
            if state['status'] != 'missing':
                if state['status'] not in {'queued', 'started', 'terminal'}:
                    raise
                # Admitted before the answer was lost: observe it through the recovered receipt.
                return {'session_id': state['session_id'], 'admission_id': state['admission_id']}, None
            retryable = retryable_storage_refusal(exc)
            if retryable and await _await_storage_backoff(job['id'], refusals):
                refusals += 1
                continue
            if retryable:
                # Backoff exhausted (or switched off) on a proven non-admission: hand the
                # occurrence to the cross-run ladder, which gates applicability itself.
                job['_model_unreachable'] = True
            error = f'{error_type_name(exc)}: {exc}'
            result = [False, f'# Cron Job: {job["id"]} (FAILED)\n\n{error}\n', '', error]
            record['refusal'] = result
            record['job'] = dict(job)
            await save()
            return None, tuple(result)


def journal_path(job_id, request_id):
    from hermes_constants import get_hermes_home
    key = hashlib.sha256(json.dumps([job_id, request_id]).encode()).hexdigest()
    return get_hermes_home() / 'cron' / 'admissions' / (key + '.json')


def _pause_identity(paused):
    """The exact pause this recovery uncertainty caused, so only that pause is ever lifted."""
    return {'paused_at': paused.get('paused_at'), 'reason': paused.get('paused_reason')} if paused else True


def replayable_completions(job_id, completions):
    """The recorded completion ids whose admission journal still exists: only journal recovery
    can replay a completion into ``mark_job_run``, so an id without one is a dead tombstone."""
    return [eid for eid in completions or () if journal_path(job_id, eid).exists()]


def pause_for_unknown(job_id, execution_id, reason):
    """The firer pauses the job for this fire's unverified admission and records that exact pause
    on the fire's journal, so the receipt that later proves the run terminal can lift it."""
    from cron.jobs import pause_job
    from utils import atomic_json_write
    paused = pause_job(job_id, reason=reason)
    journal = journal_path(job_id, execution_id)
    if paused and journal.exists():
        record = json.loads(journal.read_text(encoding='utf-8-sig'))
        record['pause_recorded'] = _pause_identity(paused)
        atomic_json_write(journal, record, mode=0o600, fsync_dir=True)


def _lift_pause(job_id, pause):
    """A verified terminal receipt resolved the uncertainty that paused the schedule: resume it iff
    the job is still held by exactly that pause (an operator's own pause/resume is never touched)."""
    from cron.jobs import get_job, resume_job
    job = get_job(job_id) if isinstance(pause, dict) else None
    if (job is not None and job.get('state') == 'paused'
            and (job.get('paused_at'), job.get('paused_reason')) == (pause['paused_at'], pause['reason'])):
        try:
            resume_job(job_id)
        except ValueError:  # a one-shot whose instant has passed stays paused for the operator
            pass


def run_canonical_job(job, *, extra_prompt=None, cancel_event=None, execution_id=None):
    from gateway.session_cron import owner_for_home, operation
    from hermes_cli.gateway_client import connect_gateway
    from hermes_constants import get_hermes_home
    from storage_user_copy import error_type_name
    from utils import atomic_json_write

    request_id = execution_id or job.get('execution_id')
    if not request_id:
        request_id = job['execution_id'] = uuid.uuid4().hex
    params = {'job_id': job['id'], 'request_id': request_id,
              'extra_prompt': extra_prompt}
    root = get_hermes_home() / 'cron' / 'admissions'
    journal = journal_path(params['job_id'], params['request_id'])
    record = {'params': params, 'receipt': None}
    if journal.exists():
        record = json.loads(journal.read_text(encoding='utf-8-sig'))
        if record['params'] != params:
            raise CronExecutionUnknown('cron admission identity conflict')
    attempted = journal.exists()
    owner = owner_for_home(get_hermes_home())

    def write_journal():
        root.mkdir(parents=True, exist_ok=True)
        atomic_json_write(journal, record, mode=0o600, fsync_dir=True)

    async def save():
        # ``observe`` runs on the owner loop when this process owns the profile: the fsynced journal
        # write (file and directory) waits in a worker, and still completes before the next step.
        await asyncio.to_thread(write_journal)

    async def observe(call):
        nonlocal attempted
        attempted = True
        await save()
        receipt, booked = await submit_fire(call, params, record, job, owner, save)
        if booked is not None:
            return booked
        record['receipt'] = receipt
        await save()
        delay, progress = .1, None
        while True:
            if cancel_event is not None and cancel_event.is_set():
                await call('cancel', receipt)
            state = await call('status', receipt)
            if state.get('progress_at') not in (None, progress):
                # The owner's agent is still working: refresh OUR ledger row (the owner's stamp is
                # fenced to the row's owner), once per owner stamp, so the stale-claim sweep measures
                # the run's silence. A wedged owner stops stamping and the sweep still fires.
                from cron.executions import touch_execution_progress
                progress = state['progress_at']
                await asyncio.to_thread(touch_execution_progress, request_id)
            if state['status'] == 'terminal':
                job.update(state.get('job_flags') or {})
                return tuple(state['result'])
            if state['status'] == 'unknown':
                raise CronExecutionUnknown('unknown_execution: cron admission was not replayed')
            await asyncio.sleep(delay)
            delay = min(delay * 2, 2.0)

    async def remote():
        async with connect_gateway() as client:
            return await observe(lambda op, data: client.rpc('cron.' + op, **data))

    try:
        if owner is not None:
            authority, loop = owner
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if current is loop:
                raise RuntimeError('cron synchronous execution must run off the owner event loop')
            return asyncio.run_coroutine_threadsafe(
                observe(lambda op, data: operation(authority, op, data)), loop).result()
        return asyncio.run(remote())
    except Exception as exc:
        if attempted:
            raise CronExecutionUnknown(f'Cron execution unverified; reconcile {journal}: {exc}') from exc
        error = f'{error_type_name(exc)}: {exc}'
        return False, f'# Cron Job: {job["id"]} (FAILED)\n\n{error}\n', '', error

def reconcile_pending(*, allow_connect=True):
    """Observe prepared fires; never submit missing or interrupted work.

    With allow_connect=False, a headless tick leaves durable receipts for the next
    live owner instead of ensuring or spawning a gateway.
    """
    from gateway.session_cron import owner_for_home, operation
    from hermes_constants import get_hermes_home
    from hermes_cli.gateway_client import connect_gateway
    from cron.executions import FIRER_FINISHED_STATES, execution_owner_live, get_execution
    from cron.jobs import get_job, pause_job
    from cron.scheduler import (_RunDelivery, _FireOwnership, _apply_agent_failure_marker,
                                _save_compose_deliver)
    from cron.scheduler_bookkeeping import fail_empty_response, finish_completed_run
    from utils import atomic_json_write
    import logging

    root = get_hermes_home() / 'cron' / 'admissions'
    for journal in sorted(root.glob('*.json')):
        try:
            record = json.loads(journal.read_text(encoding='utf-8-sig'))
            params = record['params']
            if journal != journal_path(params['job_id'], params['request_id']):
                raise ValueError('cron journal identity conflict')
            if execution_owner_live(params['request_id'], params['job_id']):
                # Its firer (this process included) still owns the row and its tail: re-saving the
                # output or re-marking the job on every tick would duplicate its side effects.
                continue
            row = get_execution(params['request_id'])
            if row is not None and row['job_id'] == params['job_id'] and row['status'] in FIRER_FINISHED_STATES:
                # The firer booked this attempt's terminal outcome itself (ownership lost, shutdown
                # interrupt, a crashed tail): the receipt is not a result to save or deliver again.
                journal.unlink(missing_ok=True)
                continue
            if 'refusal' in record:
                state = {'status': 'terminal', 'result': record['refusal'], 'job': record['job']}
            else:
                owner = owner_for_home(get_hermes_home())
                if owner is None and not allow_connect:
                    continue
                async def observe():
                    if owner is not None:
                        return await operation(owner[0], 'recover', params)
                    async with connect_gateway() as client:
                        return await client.rpc('cron.recover', **params)
                if owner is not None:
                    state = asyncio.run_coroutine_threadsafe(observe(), owner[1]).result(timeout=20)
                else:
                    state = asyncio.run(observe())
            if state['status'] == 'missing':
                # The owner holds no admission for this fire: a definite non-admission, booked as
                # the same failed run the in-submit refusal books. Only ``unknown`` pauses.
                current = get_job(params['job_id'])
                if current is None:
                    journal.unlink(missing_ok=True)
                    continue
                error = 'Cron admission missing: the owner never admitted this fire'
                state = {'status': 'terminal', 'job': current,
                         'result': [False, f'# Cron Job: {params["job_id"]} (FAILED)\n\n{error}\n', '', error]}
            if state['status'] != 'terminal':
                if state['status'] == 'unknown' and not record.get('pause_recorded'):
                    reason = 'Canonical cron unknown; no automatic re-execution'
                    record['pause_recorded'] = _pause_identity(pause_job(params['job_id'], reason=reason))
                    atomic_json_write(journal, record, mode=0o600, fsync_dir=True)
                continue
            success, output, answer, error = state['result']
            job = dict(state['job'], **(state.get('job_flags') or {}))
            job['execution_id'] = params['request_id']
            # The same result verdicts as the ordinary tail: an agent-declared [CRON_FAILURE] and a
            # blank answer are failures, whichever process books them.
            success, error, declared = _apply_agent_failure_marker(job, success, error, answer)
            delivery = _RunDelivery(job, success, error, agent_declared=declared)
            # The canonical receipt supplies the result; a dead scheduler's fire claim does not
            # authorize replay and must not prevent finishing its durable bookkeeping.
            fence = _FireOwnership(dict(job, fire_claim=None))
            _save_compose_deliver(delivery, fence, answer, output, adapters=None, loop=None,
                                 verbose=False, execution_token=None)
            fail_empty_response(delivery, answer)
            if finish_completed_run(delivery, None, params['request_id'], recovered=True):
                _lift_pause(params['job_id'], record.get('pause_recorded'))
        except Exception:
            logging.getLogger(__name__).warning('Cron receipt recovery deferred: %s', journal, exc_info=True)
