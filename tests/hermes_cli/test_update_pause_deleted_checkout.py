"""Custody whose recorded checkout was deleted is dropped, never replayed (prod loop, t_37546fb7).

An interrupted ``hermes update`` of a test Hermes parked its restart debt; the checkout was then
deleted with the retired instance. A launch still running that tree's non-editable dependency
install matched the record's identity, re-claimed the debt on every start, replayed the
dependency install into the gone tree, and the gateway start then failed (exit 78 on a
single-gateway host) forever — each replay keeping the orphan install fresh against the
janitor's 6-hour guard. The claim gate now stats the recorded project root and retires the
custody instead: one line names the profiles, the root and the reason.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import update_pause_record as pause_record

_QA_HOME = "/home/claude/.hermes/profiles/qa-rate429"


def _owed_token() -> dict:
    """The shape prod left behind: bare gateway entries, no profile field, an obligation id."""
    return {
        "resume_needed": True,
        "pause_id": "pause-deleted-root",
        "platform": "posix",
        "posix_stopped": None,
        "profiles": {},
        "posix_units": [],
        "unmapped": [{
            "pid": 776404, "ct": "ct:1796285196.770", "home": _QA_HOME,
            "argv": ["/usr/bin/python3", "-m", "hermes_cli.main", "gateway", "run", "--quiet"],
        }],
        "relaunch_retry": {"unmapped:776404": {"attempts": 5, "next_at": 0.0}},
    }


@pytest.fixture(autouse=True)
def _hermes_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))


@pytest.fixture
def fake_checkout(tmp_path, monkeypatch):
    """This process's install root, existing or deleted; records key themselves by it."""
    def make(*, exists: bool) -> Path:
        root = tmp_path / "work" / "hermes-agent-test"
        if exists:
            root.mkdir(parents=True)
        monkeypatch.setattr(pause_record, "install_root", lambda: root)
        return root
    return make


@pytest.fixture
def replay_calls(monkeypatch):
    """Every replay path funnels into one of these; a call means a (re)install was attempted."""
    calls: list[str] = []
    monkeypatch.setattr("hermes_cli.update_cmd_windows._resume_windows_gateways_after_update",
                        lambda token: calls.append("dispatcher"))
    monkeypatch.setattr("hermes_cli.update_cmd_posix_pause.resume_paused_set",
                        lambda token: calls.append("posix"))
    return calls


def test_recovery_drops_custody_whose_checkout_was_deleted(fake_checkout, replay_calls, capsys):
    root = fake_checkout(exists=False)
    pause_record.write(_owed_token(), owner=pause_record.UNOWNED)

    pause_record.recover(["status"])

    err = capsys.readouterr().err
    assert replay_calls == [], "a deleted checkout had its dependency install/gateway restart replayed"
    assert not pause_record.record_path().exists(), "the custody record survived the deleted root"
    assert pause_record._claims(pause_record.record_path()) == []
    assert str(root) in err and "qa-rate429" in err and "no longer exists" in err, err
    assert "pause-deleted-root" in pause_record._retired(pause_record.record_path()), \
        "the dropped obligation was not receipted, so a leftover copy could replay it"


def test_a_dead_claimers_claim_on_a_deleted_root_is_dropped_too(fake_checkout, replay_calls, capsys):
    """Prod's residue is a handed-back claim (rev 9), not the record: same gate must catch it."""
    root = fake_checkout(exists=False)
    pause_record.write(_owed_token(), owner=pause_record.UNOWNED)
    src = pause_record.record_path()
    body = json.loads(src.read_text(encoding="utf-8"))
    body["claimer"] = dict(pause_record.UNOWNED)
    body["rev"] = 9
    claim = src.with_name(f"{src.name}.556444.deadbeef.claim")
    claim.write_text(json.dumps(body), encoding="utf-8")
    src.unlink()

    pause_record.recover(["status"])

    assert replay_calls == []
    assert list(src.parent.glob("*.claim")) == [], "the stale claim kept replaying"
    assert str(root) in capsys.readouterr().err


def test_claim_retires_a_deleted_checkouts_record_and_hands_it_to_no_one(fake_checkout, capsys):
    fake_checkout(exists=False)
    pause_record.write(_owed_token(), owner=pause_record.UNOWNED)

    assert pause_record.claim(pause_record.record_path()) is None
    assert not pause_record.record_path().exists()
    assert "no longer exists" in capsys.readouterr().err
    assert pause_record.orphans() == [], "the deleted root's debt was still offered to the next launch"


def test_an_existing_checkout_is_claimed_exactly_as_before(fake_checkout):
    fake_checkout(exists=True)
    pause_record.write(_owed_token(), owner=pause_record.UNOWNED)

    won = pause_record.claim(pause_record.record_path())

    assert won is not None, "a live checkout's orphaned set was refused"
    mine, body = won
    assert mine.is_file() and body["token"]["pause_id"] == "pause-deleted-root"
    assert not pause_record.record_path().exists(), "the source was not retired into the claim"
    assert pause_record._retired(pause_record.record_path()) == set(), "a live obligation was retired"
