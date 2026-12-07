"""An exhausted paused-gateway relaunch is given up ONCE, so a stale claim never holds restarts hostage.

The 2026-12-06 incident: a claim left by the Dec 3 upgrade named a gateway that could not come
back, and every launch replayed it — 76 relaunch attempts and counting — while restarts of the
fleet waited on the same custody. ``recover()`` now caps the retries
(``_RELAUNCH_GIVEUP_AFTER_ATTEMPTS``): the entry is dropped with a durable ``.givenup`` receipt
and a one-time report, and when nothing else is owed the claim retires for good. The record, the
claim, the hand-back, the retirement list and the receipt are the real ones, on real files; only
the resume itself is the same stand-in the backoff test uses.
"""

from __future__ import annotations

import json
import sys

import pytest

from hermes_cli import update_pause_record as pause_record

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stand-in replaces the native resume")

DEAD_PID = 4194000  # long gone: identity checks treat it as a dead gateway owed a restart
CAP = pause_record._RELAUNCH_GIVEUP_AFTER_ATTEMPTS


def _claims() -> list:
    return pause_record._claims(pause_record.record_path())


def _failing_resume(handed: list):
    def resume(token):
        handed.append(sorted(token.get("profiles") or {}))
        raise RuntimeError("relaunch not verified alive")

    return resume


def _seed(monkeypatch, tmp_path, profiles: dict, attempts: dict[str, int]) -> dict:
    """A killed update's record whose relaunches have ALREADY burned *attempts* tries."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    token = pause_record.stamp_tree({"resume_needed": True, "profiles": dict(profiles)})
    token["relaunch_retry"] = {key: {"attempts": n, "next_at": 0} for key, n in attempts.items()}
    pause_record.write(token, owner=pause_record.UNOWNED)
    return token


def test_a_stale_claim_expires_and_later_launches_never_wait_on_the_ghost(tmp_path, monkeypatch, capsys):
    import hermes_cli.update_cmd_windows as w
    handed: list = []
    monkeypatch.setattr(w, "_resume_windows_gateways_after_update", _failing_resume(handed))
    token = _seed(monkeypatch, tmp_path, {"alpha": DEAD_PID}, {"profile:alpha": CAP - 1})

    pause_record.recover(["status"])

    assert handed == [["alpha"]], "the exhausted relaunch was not attempted one last time"
    assert _claims() == [], "the exhausted claim was re-armed instead of retired"
    assert token["pause_id"] in pause_record._retired(pause_record.record_path()), \
        "the given-up pause was not retired: a leftover copy could replay it"
    receipt = json.loads(pause_record._givenup_path(pause_record.record_path()).read_text(encoding="utf-8"))
    [entry] = receipt["entries"]
    assert entry["key"] == "profile:alpha" and entry["attempts"] == CAP
    assert entry["pause_id"] == token["pause_id"] and entry["what"] == "alpha"
    err = capsys.readouterr().err
    assert "Gave up restarting 1 gateway(s)" in err and f"alpha ({CAP} attempts)" in err

    # The card's test: the debt is gone, so the next launches run without waiting or replaying.
    for _ in range(3):
        pause_record.recover(["status"])
    assert handed == [["alpha"]], "a given-up relaunch was replayed after expiry"
    assert _claims() == [], "recovery re-armed a retired obligation"
    assert "Gave up" not in capsys.readouterr().err, "the give-up report is not one-time"


def test_give_up_drops_only_the_exhausted_entry_and_reports_once(tmp_path, monkeypatch, capsys):
    import hermes_cli.update_cmd_windows as w
    handed: list = []
    monkeypatch.setattr(w, "_resume_windows_gateways_after_update", _failing_resume(handed))
    _seed(monkeypatch, tmp_path, {"alpha": DEAD_PID, "beta": DEAD_PID},
          {"profile:alpha": CAP - 1, "profile:beta": 2})

    pause_record.recover(["status"])

    [claim] = _claims()
    owed = pause_record.read(claim)["token"]
    assert sorted(owed["profiles"]) == ["beta"], "give-up dropped the wrong entry, or beta with it"
    assert set(owed["relaunch_retry"]) == {"profile:beta"}
    assert owed["relaunch_retry"]["profile:beta"]["attempts"] == 3
    err = capsys.readouterr().err
    assert err.count("Gave up restarting 1 gateway(s)") == 1
    assert f"alpha ({CAP} attempts)" in err and "beta" not in err.split("Gave up restarting")[1].split(". Start")[0]

    # beta's window elapses: it keeps retrying on its own; alpha never comes back.
    body = json.loads(claim.read_text(encoding="utf-8"))
    body["token"]["relaunch_retry"]["profile:beta"]["next_at"] = 0
    claim.write_text(json.dumps(body), encoding="utf-8")
    pause_record.recover(["status"])
    assert handed == [["alpha", "beta"], ["beta"]], "the surviving entry did not keep its own retries"
    [claim] = _claims()
    assert sorted(pause_record.read(claim)["token"]["profiles"]) == ["beta"]
    assert "Gave up" not in capsys.readouterr().err, "the give-up report printed a second time"


def test_a_relaunch_under_the_cap_stays_owed(tmp_path, monkeypatch, capsys):
    import hermes_cli.update_cmd_windows as w
    handed: list = []
    monkeypatch.setattr(w, "_resume_windows_gateways_after_update", _failing_resume(handed))
    _seed(monkeypatch, tmp_path, {"alpha": DEAD_PID}, {"profile:alpha": CAP - 2})

    pause_record.recover(["status"])

    [claim] = _claims()
    token = pause_record.read(claim)["token"]
    assert token["profiles"] == {"alpha": DEAD_PID}, "the debt was given up before the cap"
    assert token["relaunch_retry"]["profile:alpha"]["attempts"] == CAP - 1
    assert not pause_record._givenup_path(pause_record.record_path()).exists()
    assert "Gave up" not in capsys.readouterr().err


def test_the_give_up_is_void_when_its_receipt_cannot_be_written(tmp_path, monkeypatch, capsys):
    """A void with no durable reason is worse than no void: with an unwritable receipt the entry
    stays owed and no report claims a drop that did not persist."""
    import hermes_cli.update_cmd_windows as w
    handed: list = []
    monkeypatch.setattr(w, "_resume_windows_gateways_after_update", _failing_resume(handed))
    _seed(monkeypatch, tmp_path, {"alpha": DEAD_PID}, {"profile:alpha": CAP - 1})
    pause_record._givenup_path(pause_record.record_path()).mkdir(parents=True)  # os.replace lands on a dir

    pause_record.recover(["status"])

    [claim] = _claims()
    token = pause_record.read(claim)["token"]
    assert token["profiles"] == {"alpha": DEAD_PID}, "the debt was dropped without its durable receipt"
    err = capsys.readouterr().err
    assert "Could not record the paused-gateway give-up" in err
    assert "Gave up restarting" not in err


def test_the_receipt_accumulates_across_give_ups(tmp_path, monkeypatch, capsys):
    import hermes_cli.update_cmd_windows as w
    handed: list = []
    monkeypatch.setattr(w, "_resume_windows_gateways_after_update", _failing_resume(handed))
    _seed(monkeypatch, tmp_path, {"alpha": DEAD_PID}, {"profile:alpha": CAP - 1})
    pause_record.recover(["status"])
    _seed(monkeypatch, tmp_path, {"gamma": DEAD_PID}, {"profile:gamma": CAP + 5})
    pause_record.recover(["status"])

    assert handed == [["alpha"], ["gamma"]]
    receipt = json.loads(pause_record._givenup_path(pause_record.record_path()).read_text(encoding="utf-8"))
    assert [e["key"] for e in receipt["entries"]] == ["profile:alpha", "profile:gamma"]
    assert receipt["entries"][1]["attempts"] == CAP + 6  # seeded CAP+5, then attempted once more
