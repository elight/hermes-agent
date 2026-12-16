"""Void restart rows owed by profiles that can never run a gateway again (card t_de6b1691).

A host obligation's owed set is fail-closed by design — "absence cannot prove recovery" — so a
row stays owed until a CURRENT runtime appears to cover it. When a profile dies permanently
(its directory deleted, or hollowed until it carries none of the identity markers that make
``-p <name>`` resolve), no runtime can ever cover its row, and every later ``hermes`` CLI
invocation warns about a restart that can never happen: on 2026-12-05 two standing obligations
on this host each owed the manual ``qa-rate429`` gateway whose profile dir now holds only
``cache/``, ``logs/`` and ``skills/``, while the fleet ran current code.

The expiry rule voids exactly those rows, and only where the filesystem POSITIVELY proves
unrunnability: home tombstoned (a recorded delete), or home carrying none of
``_PROFILE_IDENTITY_MARKERS`` — the same identity rule ``hermes_constants.named_profile_is_live``
uses for ``-p`` resolution. A merely ABSENT home proves nothing — main's own contract keeps a
gateway owed whose profile dir was never created — and an unreadable probe is unknown, not dead:
in both cases the row stays owed. ``default`` (home = the root the CLI is resolving from right
now) and the stopped-unmapped row (no identity to probe) never void.
"""

from __future__ import annotations

import pytest

from hermes_cli import update_cmd_fleet as fleet
from hermes_cli import update_host_obligation as host
from hermes_cli import update_receipt
from hermes_constants import profile_tombstone_path

HOLLOW = "qa-hollow"  # dir exists, carries only cache/logs/skills — no identity marker
LIVE = "qa-live"  # dir exists with config.yaml — a restartable profile whose gateway is down


def _root(monkeypatch, tmp_path):
    """A hermes root the profile probes resolve against, isolated from the test sandbox home."""
    import hermes_constants

    root = tmp_path / "root"
    (root / "profiles").mkdir(parents=True)
    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda **kw: root)
    return root


def _hollow_profile(root, name):
    home = root / "profiles" / name
    for keep in ("cache", "logs", "skills"):  # the qa-rate429 shape from the live host
        (home / keep).mkdir(parents=True)
    return home


def _live_profile(root, name):
    home = root / "profiles" / name
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("model: test\n", encoding="utf-8")
    return home


@pytest.fixture()
def obligation(monkeypatch, tmp_path):
    """An armed obligation + fleet probe on a patched checkout, per the fail-closed suite's fixtures."""
    path = tmp_path / "host-update-restart-key.json"
    monkeypatch.setattr(host, "host_obligation_path", lambda: path)
    monkeypatch.setattr(fleet, "_current_checkout_sha", lambda: "head")
    rows: list = []
    monkeypatch.setattr(
        update_receipt, "collect_fleet_versions", lambda **kw: list(rows)
    )
    return path, rows


def _current_default(rows, *served):
    rows.append(
        {
            "profile": "default",
            "state": "current",
            "code_sha": "head",
            "pid": 8,
            "served_profiles": list(served),
        }
    )


# ── the live-host reproduction ────────────────────────────────────────────────


def test_hollow_profile_row_voids_and_discharges(monkeypatch, obligation, tmp_path):
    # The 2026-12-05 shape: the record owes `default` (back and current), the manual qa-rate429
    # gateway (process dead, profile hollowed) and one stopped-unmapped. Only the hollow row
    # blocks discharge; voiding it must discharge the whole obligation.
    _path, rows = obligation
    root = _root(monkeypatch, tmp_path)
    _hollow_profile(root, HOLLOW)
    fleet._write_fleet_restart_pending_marker(
        expected_sha="head",
        runtimes=[
            {
                "kind": "gateway",
                "profile": "default",
                "pid": 7,
                "supervisor": "systemd",
            },
            {
                "kind": "gateway",
                "profile": HOLLOW,
                "pid": 890033,
                "supervisor": "manual",
            },
            {
                "kind": "gateway",
                "profile": None,
                "pid": 890033,
                "stopped_unmapped": True,
            },
        ],
    )
    _current_default(rows, "code-monkey")  # default's successor, and the unmapped row's

    assert fleet._marker_only_restart_obsolete() is True
    assert not fleet._fleet_restart_obligation_armed()


# ── the counterweight: a profile that could still come back keeps the debt ─────


def test_live_profile_with_down_gateway_still_warns(monkeypatch, obligation, tmp_path):
    # config.yaml present → the profile can be started again → "absence cannot prove recovery"
    # still stands: the obligation must NOT void the row and must NOT discharge.
    _path, rows = obligation
    root = _root(monkeypatch, tmp_path)
    _live_profile(root, LIVE)
    fleet._write_fleet_restart_pending_marker(
        expected_sha="head",
        runtimes=[
            {"kind": "gateway", "profile": "default", "pid": 7},
            {"kind": "gateway", "profile": LIVE, "pid": 9},
        ],
    )
    _current_default(rows, "code-monkey")

    assert fleet._marker_only_restart_obsolete() is False
    assert fleet._fleet_restart_obligation_armed()
    record = host.read_host_obligation()
    assert "expired_runtimes" not in record  # nothing was voided; nothing was written


# ── why: the record carries the reason when the debt outlives the void ────────


def test_void_reason_recorded_and_row_dropped_when_debt_remains(
    monkeypatch, obligation, tmp_path
):
    # One row voids (hollow), one keeps the debt (live profile, gateway down): the obligation
    # survives, and the FILE must show why the owed set shrank — the next read must not have
    # to re-void, and must still warn.
    _path, rows = obligation
    root = _root(monkeypatch, tmp_path)
    _hollow_profile(root, HOLLOW)
    _live_profile(root, LIVE)
    fleet._write_fleet_restart_pending_marker(
        expected_sha="head",
        runtimes=[
            {"kind": "gateway", "profile": "default", "pid": 7},
            {
                "kind": "gateway",
                "profile": HOLLOW,
                "pid": 890033,
                "supervisor": "manual",
            },
            {"kind": "gateway", "profile": LIVE, "pid": 9},
        ],
    )
    _current_default(rows, "code-monkey")

    assert fleet._marker_only_restart_obsolete() is False
    record = host.read_host_obligation()
    profiles = [r.get("profile") for r in record["inventory"]["runtimes"]]
    assert profiles == [
        "default",
        LIVE,
    ]  # the voided row is out of the owed set for good
    expired = record["expired_runtimes"]
    assert [e["profile"] for e in expired] == [HOLLOW]
    assert (
        expired[0]["pid"] == 890033
    )  # the original row's bookkeeping is kept beside the reason
    assert "no runnable config" in expired[0]["reason"]

    # Second read: still only the live row's debt; no double-voiding, no repeated amend.
    assert fleet._marker_only_restart_obsolete() is False
    assert [e["profile"] for e in host.read_host_obligation()["expired_runtimes"]] == [
        HOLLOW
    ]

    rows.append({"profile": LIVE, "state": "current", "code_sha": "head", "pid": 10})
    assert (
        fleet._marker_only_restart_obsolete() is True
    )  # debt settles once its live row returns
    assert not fleet._fleet_restart_obligation_armed()


# ── the other provable deaths ─────────────────────────────────────────────────


def test_tombstoned_profile_voids(monkeypatch, obligation, tmp_path):
    _path, rows = obligation
    root = _root(monkeypatch, tmp_path)
    home = _live_profile(root, LIVE)  # identity present, but a delete recorded over it
    profile_tombstone_path(home).parent.mkdir(parents=True, exist_ok=True)
    profile_tombstone_path(home).write_bytes(b"deleted\n")
    fleet._write_fleet_restart_pending_marker(
        expected_sha="head",
        runtimes=[
            {"kind": "gateway", "profile": "default", "pid": 7},
            {"kind": "gateway", "profile": LIVE, "pid": 9},
        ],
    )
    _current_default(rows, "code-monkey")

    assert fleet._marker_only_restart_obsolete() is True
    assert not fleet._fleet_restart_obligation_armed()


def test_absent_profile_dir_keeps_the_row(monkeypatch, obligation, tmp_path):
    # ABSENCE is not proof. Main's contract (test_startup_warn_kept_when_receipt_owed_gateway_
    # is_down) owes gateways whose profile dirs were never created at all, and an inventory may
    # name a home this process cannot see. A missing directory leaves the debt standing.
    path, rows = obligation
    _root(monkeypatch, tmp_path)  # profiles/ exists; the named home does not
    fleet._write_fleet_restart_pending_marker(
        expected_sha="head",
        runtimes=[
            {"kind": "gateway", "profile": "default", "pid": 7},
            {"kind": "gateway", "profile": LIVE, "pid": 9},
        ],
    )
    _current_default(rows, "code-monkey")

    assert fleet._marker_only_restart_obsolete() is False
    assert fleet._fleet_restart_obligation_armed()
    import json

    assert "expired_runtimes" not in json.loads(path.read_text())


# ── fail-closed: unreadable is unknown, not dead ──────────────────────────────


def test_unreadable_probe_keeps_the_row(monkeypatch, obligation, tmp_path):
    _path, rows = obligation
    root = _root(monkeypatch, tmp_path)
    home = _hollow_profile(root, HOLLOW)
    import hermes_cli.update_cmd_fleet_owed_expiry as expiry

    real = expiry._lstat

    def flaky(p):
        if p.parent == home:  # every identity-marker probe goes dark
            raise OSError(5, "EIO")
        return real(p)

    monkeypatch.setattr(expiry, "_lstat", flaky)
    fleet._write_fleet_restart_pending_marker(
        expected_sha="head",
        runtimes=[
            {"kind": "gateway", "profile": "default", "pid": 7},
            {"kind": "gateway", "profile": HOLLOW, "pid": 9},
        ],
    )
    _current_default(rows, "code-monkey")

    assert fleet._marker_only_restart_obsolete() is False  # unknown is not dead
    assert fleet._fleet_restart_obligation_armed()
    assert "expired_runtimes" not in host.read_host_obligation()


def test_default_and_unmapped_rows_never_void(monkeypatch, obligation, tmp_path):
    # `default`'s home is the root this very CLI resolves from — if the probe "loses" it the
    # right answer is still "keep the debt". The unmapped row has no identity to probe at all.
    _path, rows = obligation
    _root(
        monkeypatch, tmp_path
    )  # profiles/ exists; NO home for default, and no named rows
    fleet._write_fleet_restart_pending_marker(
        expected_sha="head",
        runtimes=[
            {"kind": "gateway", "profile": "default", "pid": 7},
            {"kind": "gateway", "profile": None, "pid": 9, "stopped_unmapped": True},
        ],
    )
    rows.append({"profile": "work", "state": "current", "code_sha": "head", "pid": 8})

    assert (
        fleet._marker_only_restart_obsolete() is False
    )  # default's debt is kept, not voided
    assert fleet._fleet_restart_obligation_armed()


# ── the pure probe rule ───────────────────────────────────────────────────────


def test_probe_rule_refuses_names_it_cannot_resolve(monkeypatch, tmp_path):
    from hermes_cli.update_cmd_fleet_owed_expiry import profile_is_unrunnable

    _root(monkeypatch, tmp_path)
    assert profile_is_unrunnable("") == (False, "")  # unmapped row
    assert profile_is_unrunnable("default") == (False, "")  # the root itself
    assert profile_is_unrunnable("No Uppercase") == (
        False,
        "",
    )  # cannot name a profile dir
    # A missing home proves nothing (main owes never-created profiles); it must NOT void.
    assert profile_is_unrunnable("ghost-profile") == (False, "")
    # A home that exists and is hollow proves it: the qa-rate429 shape.
    home = tmp_path / "root" / "profiles" / HOLLOW
    (home / "cache").mkdir(parents=True)
    unrunnable, reason = profile_is_unrunnable(HOLLOW)
    assert unrunnable and "no runnable config" in reason
