"""Who may call a worker's death an owner-wire loss, and what the owner does with that claim.

The death is decided by exception IDENTITY at the two owner-wire sites, never by a string in the
error text (t_de9e74d4 round 2: the strings that name the fault sit in the worker's own output,
which any card bug can quote, and the head string that is not the worker's words
(``managed_worker_failed``) is shared by ordinary card bugs).

The suicide fence is deliberately untouched: a worker that cannot hand its result to its owner
still dies rather than run on unpersisted. All that changes is that it says so — a closed-set
frame reason plus exit code 79 — so the dispatcher books the death as infrastructure instead of
charging the card.
"""

from __future__ import annotations

import logging
import types

import pytest

from agent import managed_worker
from agent.runtime_session_store import OwnerReceiptTimeout, OwnerUnavailable, WorkerPersistenceError
from gateway import session_managed_worker
from hermes_cli import kanban_db as kb
from hermes_cli.gateway_client import GatewayClientError
from hermes_cli.kanban_worker_client import OwnerAdmissionUnknown
from hermes_cli.owner_wire_loss import is_owner_wire_loss

WIRE_LOSS = "owner_wire_loss"


def _wrapped(exc):
    """The store's raise sites reach main() through layers that re-raise with a context."""
    try:
        try:
            raise exc
        except BaseException as inner:
            raise RuntimeError("turn failed") from inner
    except RuntimeError as outer:
        return outer


def _chained(exc):
    """Same again, but carried as an implicit ``__context__`` (bare re-raise in an except block)."""
    try:
        try:
            raise exc
        except BaseException:
            raise RuntimeError("turn failed")
    except RuntimeError as outer:
        return outer


@pytest.mark.parametrize("exc", [
    pytest.param(OwnerReceiptTimeout("worker_receipt_timeout"), id="receipt-wait-timeout"),
    pytest.param(OwnerUnavailable("owner_unavailable"), id="owner-not-discoverable"),
    pytest.param(OwnerAdmissionUnknown("Kanban execution unknown; retained by owner"), id="admission-unknown"),
    pytest.param(_wrapped(OwnerReceiptTimeout("worker_receipt_timeout")), id="wrapped-cause"),
    pytest.param(_chained(OwnerUnavailable("owner_unavailable")), id="chained-context"),
])
def test_the_owner_wire_raise_sites_are_recognised(exc):
    assert is_owner_wire_loss(exc) is True
    reason, code = managed_worker.death_frame(exc)
    assert (reason, code) == (WIRE_LOSS, kb.KANBAN_OWNER_WIRE_LOSS_EXIT_CODE)


@pytest.mark.parametrize("base", [
    # Each of these is what the three raise sites raised BEFORE t_fce58510, or a quote of their
    # text: same type, same words, zero classification power. A card bug that prints any of it
    # must still be charged a failure (t_de9e74d4 round 2 is why this test exists).
    pytest.param(TimeoutError("worker_receipt_timeout"), id="plain-timeout-quoting-the-site"),
    pytest.param(WorkerPersistenceError("worker_receipt_timeout"), id="fence-error-quoting-the-site"),
    pytest.param(WorkerPersistenceError("owner_unavailable"), id="fence-error-owner-unavailable"),
    pytest.param(GatewayClientError("Kanban execution unknown; retained by owner"), id="plain-gateway-error"),
])
def test_quoting_a_wire_loss_site_classifies_nothing(base):
    assert is_owner_wire_loss(base) is False
    assert is_owner_wire_loss(_wrapped(base)) is False
    assert managed_worker.death_frame(base) == ("managed_worker_failed", 1)


@pytest.mark.parametrize("exc", [
    # The persistence fence's other reasons: the worker's own fault, or an operator's. None of
    # them is a lost wire, and none may be forgiven.
    pytest.param(WorkerPersistenceError("unsafe_outbox"), id="fence-unsafe-outbox"),
    pytest.param(WorkerPersistenceError("synchronous_self_rpc"), id="fence-self-rpc"),
    pytest.param(WorkerPersistenceError("pending_receipt"), id="fence-pending-receipt"),
    pytest.param(WorkerPersistenceError("permission_denied"), id="fence-permission"),
    pytest.param(WorkerPersistenceError(), id="persist-no-args"),
    pytest.param(TimeoutError(), id="timeout-no-args"),
    pytest.param(TimeoutError("gateway_start_wait_timeout"), id="unrelated-timeout"),
    pytest.param(GatewayClientError("Gateway disconnected; turn outcome is unknown."), id="other-gateway-error"),
    pytest.param(GatewayClientError("prefix Kanban execution unknown; retained by owner suffix"),
                 id="substring-is-not-identity"),
    pytest.param(RuntimeError("KeyError: workspace"), id="ordinary-card-bug"),
    pytest.param(ValueError(), id="bare-value-error"),
    pytest.param(None, id="no-exception"),
])
def test_nothing_else_is_an_owner_wire_loss(exc):
    """Identity, not substring, and only these reasons: a card bug must never be requeued free."""
    assert is_owner_wire_loss(exc) is False
    assert managed_worker.death_frame(exc) == ("managed_worker_failed", 1)


def test_a_cause_cycle_terminates():
    """The chain walk is bounded by the same ``seen`` guard ``credential_failure_flags`` uses."""
    exc = RuntimeError("loop")
    exc.__context__ = exc
    assert is_owner_wire_loss(exc) is False


class _FakeStream:
    def close(self):
        pass


class _FakeChannel:
    """Stands in for the framed stdout channel so main() needs no real file descriptors."""

    sent: list[dict] = []

    def __init__(self, stream):
        self.stream = _FakeStream()

    def send(self, kind, **payload):
        _FakeChannel.sent.append({"type": kind, **payload})


def _run_main(monkeypatch, exc):
    """Drive the real ``managed_worker.main()`` with only the process plumbing faked."""
    _FakeChannel.sent = []
    monkeypatch.setattr(managed_worker, "WorkerChannel", _FakeChannel)
    # Fakes cover exactly the process plumbing main() touches, including the stdin control
    # claim upstream added: main() must not read or reorder the harness's real fds. sys is
    # faked because pytest's input capture replaces sys.stdin with an object whose fileno()
    # raises — the claim step must see plumb fds, and the fakes above absorb them.
    monkeypatch.setattr(managed_worker, "sys", types.SimpleNamespace(
        stdin=types.SimpleNamespace(fileno=lambda: 0),
        stdout=types.SimpleNamespace(fileno=lambda: 1),
        stderr=types.SimpleNamespace(fileno=lambda: 2),
        platform="linux"))
    monkeypatch.setattr(managed_worker, "os", types.SimpleNamespace(
        fdopen=lambda *_a, **_k: _FakeStream(), dup=lambda _fd: 42, dup2=lambda *_a: None,
        open=lambda *_a, **_k: 43, devnull="/dev/null", O_RDONLY=0, close=lambda *_a: None))
    monkeypatch.setattr(managed_worker, "hello", lambda: {"pid": 1, "birth": 0.0, "ancestors": []})
    monkeypatch.setattr(managed_worker, "read_frame", lambda _stream: {})
    monkeypatch.setattr(managed_worker, "validate_bootstrap", lambda frame: frame)

    def _execute(frame, channel, *_extra):
        raise exc

    monkeypatch.setattr(managed_worker, "execute", _execute)
    monkeypatch.setattr(managed_worker.logger, "exception", lambda *args: None)
    return managed_worker.main()


@pytest.mark.parametrize("exc", [
    OwnerUnavailable("owner_unavailable"),
    OwnerReceiptTimeout("worker_receipt_timeout"),
    OwnerAdmissionUnknown("Kanban execution unknown; retained by owner"),
])
def test_main_exits_79_with_the_wire_loss_reason(kanban_free_home, monkeypatch, exc):
    """The frame must stay an exact ``{type, reason}`` dict: the owner compares it literally."""
    assert _run_main(monkeypatch, exc) == kb.KANBAN_OWNER_WIRE_LOSS_EXIT_CODE
    assert _FakeChannel.sent[-1] == {"type": "error", "reason": WIRE_LOSS}


@pytest.mark.parametrize("exc, base", [
    # The named deaths are ADDITIVE. Every handler written for the older type must still catch
    # what these raise sites raise now: the persistence fence, the turn layer's TimeoutError, and
    # the submitter's ``except (KeyError, ValueError, OSError)`` (GatewayClientError is a ValueError).
    pytest.param(OwnerReceiptTimeout("x"), TimeoutError, id="receipt-timeout-is-still-a-timeout"),
    pytest.param(OwnerUnavailable("x"), WorkerPersistenceError, id="unavailable-is-still-a-fence-error"),
    pytest.param(OwnerAdmissionUnknown("x"), GatewayClientError, id="unknown-is-still-a-gateway-error"),
])
def test_naming_a_death_did_not_move_it_out_of_its_existing_handler(exc, base):
    assert isinstance(exc, base)


@pytest.mark.parametrize("exc", [
    WorkerPersistenceError("unsafe_outbox"),   # the suicide fence, unchanged
    RuntimeError("KeyError: workspace"),       # an ordinary card bug
])
def test_main_keeps_todays_frame_and_exit_code_for_every_other_death(kanban_free_home, monkeypatch, exc):
    assert _run_main(monkeypatch, exc) == 1
    assert _FakeChannel.sent[-1] == {"type": "error", "reason": "managed_worker_failed"}


@pytest.fixture
def kanban_free_home(tmp_path, monkeypatch):
    """main() only reads the environment through the fakes above; keep HERMES_HOME isolated anyway."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    return tmp_path


# --- the one-shot submitter's exit code ------------------------------------------------------

def _submit_with(monkeypatch, capsys, exc):
    """Drive ``_submit`` with only the owner round-trip faked, and report what it exited with."""
    from hermes_cli import kanban_worker_client as client
    for key, value in {'HERMES_KANBAN_BOARD': 'b', 'HERMES_KANBAN_TASK': 't', 'HERMES_KANBAN_RUN_ID': '7',
                       'HERMES_KANBAN_CLAIM_LOCK': 'lock', 'HERMES_KANBAN_DB': 'board.db'}.items():
        monkeypatch.setenv(key, value)

    def _refuse(params, db):
        raise exc

    monkeypatch.setattr(client, 'run', _refuse)
    # Pid adoption is plumbing since upstream's adopt-on-reclaim landed; this test's charge is
    # the refusal classification, so the register step is faked to succeed.
    monkeypatch.setattr(client, '_register_worker', lambda params, board_db: True)
    code = client._submit()
    return code, capsys.readouterr().err


def test_submitter_exits_79_when_the_owner_is_holding_the_result(monkeypatch, capsys):
    """Same operator-visible line as before; only the exit code changes, and that is the charge."""
    code, err = _submit_with(monkeypatch, capsys, OwnerAdmissionUnknown('Kanban execution unknown; retained by owner'))
    assert code == kb.KANBAN_OWNER_WIRE_LOSS_EXIT_CODE
    assert 'Kanban owner refused: Kanban execution unknown; retained by owner' in err


def test_submitter_still_exits_1_for_an_ordinary_owner_refusal(monkeypatch, capsys):
    """The new branch sits above the old one: it must catch the marker and nothing else."""
    code, err = _submit_with(monkeypatch, capsys, GatewayClientError('Kanban requires the assigned local profile owner'))
    assert code == 1
    assert 'Kanban owner refused: Kanban requires the assigned local profile owner' in err


# --- the owner's side of the frame ----------------------------------------------------------

def test_the_owner_reads_the_new_reason_and_the_old_one():
    """Widening a closed set, not relaxing the schema: both must still be exact ``{type, reason}``."""
    assert session_managed_worker.worker_error_reason({"type": "error", "reason": "managed_worker_failed"}) \
        == "managed_worker_failed"
    assert session_managed_worker.worker_error_reason({"type": "error", "reason": WIRE_LOSS}) == WIRE_LOSS


@pytest.mark.parametrize("frame", [
    pytest.param({"type": "error", "reason": "worker_chose_this"}, id="unknown-reason"),
    pytest.param({"type": "error", "reason": WIRE_LOSS, "traceback": "secret"}, id="over-furnished"),
    pytest.param({"type": "error"}, id="no-reason"),
    pytest.param({"type": "error", "reason": {"nested": WIRE_LOSS}}, id="non-string-reason"),
    pytest.param({"type": "result", "reason": WIRE_LOSS}, id="wrong-type"),
])
def test_the_owner_still_rejects_any_other_error_frame(frame):
    """Anything else falls through to ``invalid_worker_frame`` exactly as before."""
    assert session_managed_worker.worker_error_reason(frame) is None


def test_worker_error_reason_survives_a_non_dict_frame():
    assert session_managed_worker.worker_error_reason(logging.INFO) is None


# --- the exit code the authority books from the exception ------------------------------------

@pytest.mark.parametrize("exc, expected", [
    # ``worker_failure_flags`` is what ``gateway.session_kanban`` now hands ``turn_exit_code`` on
    # every worker exception, so this pair is the authority's own witness for a lost wire: the
    # durable ``worker_result`` event carries 79 even when the log trailer is lost to a restart.
    pytest.param(OwnerUnavailable("owner_unavailable"), kb.KANBAN_OWNER_WIRE_LOSS_EXIT_CODE, id="wire-loss"),
    pytest.param(OwnerAdmissionUnknown("Kanban execution unknown; retained by owner"),
                 kb.KANBAN_OWNER_WIRE_LOSS_EXIT_CODE, id="admission-unknown"),
    pytest.param(WorkerPersistenceError("unsafe_outbox"), 1, id="fence-still-a-card-failure"),
    pytest.param(RuntimeError("KeyError: workspace"), 1, id="card-bug"),
])
def test_the_authority_books_a_lost_wire_as_exit_79(exc, expected):
    from hermes_cli.turn_exit import turn_exit_code, worker_failure_flags
    assert turn_exit_code(None, kanban_worker=True, **worker_failure_flags(exc)) == expected


def test_the_credential_exits_still_win_when_the_wire_is_fine():
    """The new flag must not swallow the quota wall (75) or the re-login park (78)."""
    from hermes_cli.turn_exit import turn_exit_code
    assert turn_exit_code(None, kanban_worker=True,
                          credentials_rate_limited=True) == kb.KANBAN_RATE_LIMIT_EXIT_CODE
    assert turn_exit_code(None, kanban_worker=True,
                          credentials_terminal=True) == kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE
    # ``worker_failure_flags`` returns one family or the other, never both: a lost wire is decided
    # first because a credential diagnosis taken while the owner was already unreachable is a guess.
    from hermes_cli.turn_exit import worker_failure_flags
    assert worker_failure_flags(OwnerUnavailable("owner_unavailable")) == {"owner_wire_loss": True}
