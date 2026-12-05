"""Obligations pinned to an abandoned (unreachable) SHA self-quarantine with a receipt.

Field defect: an update pulled a detached checkout that was later abandoned and the tree returned
to main. The host restart obligation still demanded a restart serving that SHA; the checkout can
never contain it again, so no restart — however many real ones ran — could discharge it, and the
fail-closed startup warning fired forever. The fix proves the debt undischargeable (git reports
NOT-an-ancestor or the object is gone AND no live runtime reports that code) and moves the record
into a quarantine receipt. Everything uncertain keeps the obligation and the warning standing.
"""

import json
from types import SimpleNamespace

import pytest

import hermes_cli.update_host_obligation as host_obligation
import hermes_cli.update_cmd_fleet as fleet
from hermes_cli.update_cmd_fleet import sha_reach

DEAD_SHA = "a6d60eda2aa6d0bf59189a79647ca8e35600a141"
LIVE_SHA = "6765aaa0591c8c424b2fcd1280011445fbb5aa71"
OTHER_SHA = "e49d91d7dd000000000000000000000000000000"


def _arm(tmp_path, monkeypatch, expected_sha=DEAD_SHA):
    """Point the host-obligation record at *tmp_path* and arm it like an update would."""
    monkeypatch.setattr(
        "hermes_cli.update_restart_recovery._host_state_dir", lambda: tmp_path
    )
    assert host_obligation.write_host_obligation(
        expected_sha=expected_sha,
        runtimes=[
            {
                "kind": "gateway",
                "profile": "qa-rate429",
                "pid": 890033,
                "supervisor": "manual",
                "code_sha": DEAD_SHA,
                "restart_via": "manual",
            }
        ],
        profile="default",
        owner="update-pid-1",
    )
    return host_obligation._owed_path()


def _fake_git(monkeypatch, returncode, stderr=""):
    calls = []

    def fake_run_git(git_cmd, args, **kwargs):
        calls.append(list(args))
        return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    monkeypatch.setattr("hermes_cli.update_custody.run_git", fake_run_git)
    return calls


def _fake_fleet(monkeypatch, rows=None, raises=False):
    def collect():
        if raises:
            raise RuntimeError("fleet unreadable")
        return rows or []

    monkeypatch.setattr("hermes_cli.update_receipt.collect_fleet_versions", collect)


# ---------------------------------------------------------------- the ancestry proof


def test_merge_base_says_no_is_proved_unreachable(monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 1)
    assert sha_reach._ancestry_proof(DEAD_SHA) == "unreachable"


def test_missing_object_is_proved_unreachable(monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 128, stderr=f"fatal: Not a valid object name {DEAD_SHA}")
    assert sha_reach._ancestry_proof(DEAD_SHA) == "unreachable"


def test_a_non_object_name_never_proves_absence(monkeypatch):
    """``not a valid object name`` proves a lost commit only when the record named something
    git could have held. A short non-hex token (a hand-written record, a test fixture string)
    means the name never existed here — that is unknown, and the obligation must stand."""
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 128, stderr="fatal: Not a valid object name old")
    assert sha_reach._ancestry_proof("old") == "unknown"


def test_merge_base_says_yes_is_reachable(monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 0)
    assert sha_reach._ancestry_proof(DEAD_SHA) == "reachable"


def test_unexpected_git_answer_is_unknown_not_unreachable(monkeypatch):
    """Fail-closed: a git error (broken repo, timeout) must never read as proof of absence."""
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 128, stderr="fatal: not a git repository")
    assert sha_reach._ancestry_proof(DEAD_SHA) == "unknown"
    calls = _fake_git(monkeypatch, 99)
    assert sha_reach._ancestry_proof(DEAD_SHA) == "unknown"
    assert calls == [["merge-base", "--is-ancestor", DEAD_SHA, "HEAD"]]


def test_build_stamped_image_can_never_prove_absence(monkeypatch):
    """A Docker/ZIP image has no history to walk: unknown forever, obligation stands."""
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity",
        lambda: {"source": "build-file", "sha": LIVE_SHA},
    )
    _fake_git(
        monkeypatch, 1
    )  # would be "no" on a git checkout; must not even be consulted
    assert sha_reach._ancestry_proof(DEAD_SHA) == "unknown"


def test_probe_exception_is_unknown(monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )

    def boom(*args, **kwargs):
        raise OSError("git exploded")

    monkeypatch.setattr("hermes_cli.update_custody.run_git", boom)
    assert sha_reach._ancestry_proof(DEAD_SHA) == "unknown"


# ---------------------------------------------------------------- the live-runtime leg


def test_live_runtime_serving_the_dead_sha_is_found(monkeypatch):
    _fake_fleet(monkeypatch, [{"profile": "qa-rate429", "code_sha": DEAD_SHA}])
    assert sha_reach.live_runtime_reports(DEAD_SHA) is True


def test_empty_fleet_reports_nothing(monkeypatch):
    _fake_fleet(monkeypatch, [{"profile": "default", "code_sha": LIVE_SHA}])
    assert sha_reach.live_runtime_reports(DEAD_SHA) is False


def test_unreadable_fleet_is_unknown(monkeypatch):
    _fake_fleet(monkeypatch, raises=True)
    assert sha_reach.live_runtime_reports(DEAD_SHA) is None


# ---------------------------------------------------------------- quarantine behaviour


def test_unreachable_sha_obligation_self_clears_with_receipt(tmp_path, monkeypatch):
    """Acceptance (1): proved-dead debt moves into a durable receipt; nothing left standing."""
    path = _arm(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 1)
    _fake_fleet(monkeypatch, [])

    assert sha_reach.quarantine_if_unreachable(DEAD_SHA) is True
    assert not path.exists()

    receipt_path = (
        path.parent / "update-restart-quarantine" / f"{path.stem}.unreachable-sha.json"
    )
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert (
        receipt["expected_sha"] == DEAD_SHA
    )  # the original terms survive into the receipt
    assert receipt["inventory"]["runtimes"][0]["profile"] == "qa-rate429"
    quarantined = receipt["quarantined"]
    assert "not an ancestor" in quarantined["reason"]
    assert quarantined["expected_sha"] == DEAD_SHA
    assert quarantined["at"] and quarantined["pid"]


def test_receipt_is_written_before_the_record_is_removed(tmp_path, monkeypatch):
    """A crash between the two steps must leave a standing obligation, never a silent void: the
    receipt write happens first, so an interrupted quarantine can only duplicate a receipt."""
    path = _arm(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 1)
    _fake_fleet(monkeypatch, [])
    writes = []
    real_write = host_obligation._write_record

    def spy_write(record_path, record):
        writes.append((record_path, path.exists()))
        return real_write(record_path, record)

    monkeypatch.setattr(host_obligation, "_write_record", spy_write)
    assert sha_reach.quarantine_if_unreachable(DEAD_SHA) is True
    assert (
        writes and writes[-1][1] is True
    )  # receipt landed while the record still existed


def test_live_runtime_serving_the_sha_keeps_the_obligation(tmp_path, monkeypatch):
    """The restart is owed to a runtime still serving the dead code: warning must keep firing."""
    path = _arm(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 1)
    _fake_fleet(monkeypatch, [{"profile": "qa-rate429", "code_sha": DEAD_SHA}])

    assert sha_reach.quarantine_if_unreachable(DEAD_SHA) is False
    assert path.exists()
    assert not (path.parent / "update-restart-quarantine").exists()


def test_unreadable_fleet_keeps_the_obligation(tmp_path, monkeypatch):
    path = _arm(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 1)
    _fake_fleet(monkeypatch, raises=True)

    assert sha_reach.quarantine_if_unreachable(DEAD_SHA) is False
    assert path.exists()


def test_reachable_sha_never_quarantines(tmp_path, monkeypatch):
    path = _arm(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 0)
    _fake_fleet(monkeypatch, [])

    assert sha_reach.quarantine_if_unreachable(LIVE_SHA) is False
    assert path.exists()


def test_record_rearmed_under_the_probe_is_left_alone(tmp_path, monkeypatch):
    """Judged against the dead SHA, but the armed record now names a newer one: that is fresh,
    dischargeable debt — not ours to clear."""
    path = _arm(tmp_path, monkeypatch, expected_sha=LIVE_SHA)
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 1)
    _fake_fleet(monkeypatch, [])

    assert sha_reach.quarantine_if_unreachable(DEAD_SHA) is False
    assert path.exists()


def test_empty_sha_is_never_a_quarantine_request(monkeypatch):
    _fake_git(monkeypatch, 1)
    assert sha_reach.quarantine_if_unreachable("") is False


# ---------------------------------------------------------------- facade wiring


@pytest.fixture
def _armed_facade(monkeypatch):
    """The discharge gate's inputs with: obligation owed on DEAD_SHA, HEAD elsewhere, and the
    checkout reporting the SHA not contained."""
    monkeypatch.setattr(
        fleet,
        "_obligation_fields",
        lambda: {"expected_sha": DEAD_SHA, "inventory": "[]"},
    )
    monkeypatch.setattr(
        fleet, "_marker_owed_gateways", lambda inventory: {("gateway", "qa-rate429")}
    )
    monkeypatch.setattr(fleet, "_current_checkout_sha", lambda: OTHER_SHA)
    monkeypatch.setattr(
        "hermes_cli.update_cmd_fleet_checkout.checkout_contains", lambda sha: False
    )
    cleared = []
    monkeypatch.setattr(
        fleet, "_clear_fleet_restart_pending_marker", lambda: cleared.append(True)
    )
    return cleared


def test_newer_head_on_a_dead_sha_quarantines_instead_of_warning_forever(
    _armed_facade, monkeypatch
):
    seen = []
    monkeypatch.setattr(
        "hermes_cli.update_cmd_fleet.sha_reach.quarantine_if_unreachable",
        lambda sha: seen.append(sha) or True,
    )

    assert fleet._marker_only_restart_obsolete() is True
    assert seen == [DEAD_SHA]
    assert _armed_facade == [True]  # the legacy per-home breadcrumb was swept too


def test_still_dischargeable_debt_stays_with_the_newer_pull(_armed_facade, monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.update_cmd_fleet.sha_reach.quarantine_if_unreachable",
        lambda sha: False,
    )

    assert fleet._marker_only_restart_obsolete() is False
    assert _armed_facade == []  # nothing cleared: a newer pull owns a live obligation


def test_quarantine_write_failure_leaves_the_obligation_up(tmp_path, monkeypatch):
    """An unwritable quarantine (OSError anywhere in the locked pass) must NOT clear the
    obligation: fail-closed end to end, the warning keeps firing."""
    path = _arm(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.build_info.get_code_identity", lambda: {"source": "git"}
    )
    _fake_git(monkeypatch, 1)
    _fake_fleet(monkeypatch, [])

    class _Locked:  # a mutex context that opens, then makes the removal fail
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(host_obligation, "_record_mutex", lambda p: _Locked())
    monkeypatch.setattr(host_obligation, "_write_record", lambda p, r: None)
    monkeypatch.setattr(
        type(path),
        "unlink",
        lambda self, missing_ok=False: (_ for _ in ()).throw(OSError("disk")),
    )

    assert sha_reach.quarantine_if_unreachable(DEAD_SHA) is False
    assert path.exists()  # record intact: the obligation still stands
