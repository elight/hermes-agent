"""Whether the fleet-restart-pending marker still owes a restart at all.

Split verbatim out of ``hermes_cli/update_cmd_fleet/__init__.py`` (the FILE_LINES folder fold).
The judgment reads the marker's recorded obligation, the checkout, and the live fleet, and
settles the marker only on positive proof: the recorded gateways already serve the code on disk,
or nothing was ever owed, or the debt is undischargeable (``sha_reach`` quarantines that case).
Shared helpers resolve through the facade at call time (``from hermes_cli import
update_cmd_fleet``), never as top-level from-imports: the binding stays live, so origin-module
test patches remain effective — the same contract the flat origin module documented.
"""

import json
import logging

# Log-record parity with the origin module.
logger = logging.getLogger("hermes_cli.update_cmd")


def _marker_only_restart_obsolete() -> bool:
    """Settle only the inventory stored with this marker's target SHA.

    Historical receipts cannot narrow this obligation. Malformed or unsupported inventories stay
    fail-closed; empty discovery never proves a stopped gateway recovered. Two shapes record no
    obligation and settle without one: an explicit empty inventory (a pull that found no gateway,
    #115311) clears outright, and an inventory-less marker (the pre-inventory writer, or a tail
    that died before its inventory was recorded, #115638) clears once every live gateway is
    current on the checkout — there is no recorded owed set, so the fleet running the code on disk
    is the whole of the evidence the marker's warning can be about, even after HEAD moved past
    ``expected_sha`` by an out-of-band pull — and so does an inventory-less record armed with no
    SHA at all (a no-op update whose head capture failed, #125952): with no owed set and no SHA,
    the checkout is the only code it can be held to. With no live gateway at all, the inventory-less marker
    asks the host instead (``update_cmd_fleet_gatewayless``): it clears when no profile left a
    gateway that should be running and every live runtime is supervisor-owned or handed off, so a
    Desktop-only install stops failing every later update (#118742).

    A serve/dashboard row whose supervisor owns the restart (Desktop backend, systemd/launchd
    unit, Windows service) is outside the gateway matrix's evidence, not evidence against it —
    the same boundary ``_receipt_owed_gateways`` draws for receipts (#115090) and the restart
    phase draws for the Desktop backend (#111494). Counting it made the warning permanently
    undischargeable on every host that runs a dashboard. A manual-serve row still needs its
    durable handoff (``defer_manual_serve``), and an unclassified backend stays fail-closed.
    Discharging here strands nobody: the same row is still accounted at update time by
    ``update_inventory.report_unaccounted_runtimes``, which prints it and records an owed restart when the restart
    phase never touched it — this marker only stops re-warning about it on every later startup.

    A row owed by a profile that can never host a gateway again (a delete recorded as a
    tombstone, or a home hollowed below the identity markers ``-p`` resolves) is voided before
    the subset gate, with the reason recorded in the file (``_void_expired_owed_rows``): no
    runtime can ever cover such a row, so keeping it turns the warning into permanent noise
    indistinguishable from a real restart debt. A merely absent directory and an unreadable
    probe are not proof, and ``default`` and stopped-unmapped rows never void.
    """
    from hermes_cli import update_cmd_fleet as _fleet
    from hermes_cli.update_cmd_fleet_checkout import checkout_contains

    try:
        fields = _fleet._obligation_fields()
        if fields is None:
            return False
        expected_sha = fields.get("expected_sha", "").strip()
        owed = _fleet._marker_owed_gateways(json.loads(fields.get("inventory", "null")))
    except (OSError, UnicodeError, ValueError):
        return False
    if owed is not None and not owed:
        # A pull that recorded no gateway runtime owes no restart; clearing avoids the
        # stuck "Fleet restart incomplete" loop on Desktop-hosted (no-service) installs.
        _fleet._clear_fleet_restart_pending_marker()
        logger.debug("Fleet-restart-pending marker discharged: no gateway obligation recorded")
        return True
    if owed is not None and not expected_sha:
        return False  # an inventoried obligation without its SHA can never be proven
    checkout_sha = _fleet._current_checkout_sha()
    if owed is not None and checkout_sha != expected_sha and not checkout_contains(expected_sha):
        # A newer pull moved HEAD; it owns a fresh obligation. But when the tree moved off a SHA no
        # restart can EVER serve again — an abandoned detached checkout, rebased away, gone from git
        # — the debt is undischargeable and the fail-closed warning fires forever through any number
        # of healthy restarts. Prove it unreachable (git says not-an-ancestor or the object is gone,
        # AND no live runtime reports that code) and quarantine the record with a durable receipt.
        from hermes_cli.update_cmd_fleet.sha_reach import quarantine_if_unreachable

        if quarantine_if_unreachable(expected_sha):
            _fleet._clear_fleet_restart_pending_marker()  # and the legacy per-home breadcrumb
            logger.debug("Fleet-restart-pending marker quarantined: %s unreachable from HEAD", expected_sha[:10])
            return True
        return False  # still dischargeable (or unprovable): a newer pull owns it
    # HEAD may sit past ``expected_sha`` by a carried local commit (a cherry-picked hotfix) that no
    # pull made and no fresh obligation covers; the fleet is held to the code it actually runs, which
    # is what an equality gate on ``expected_sha`` could never discharge (#119367).
    target_sha = checkout_sha
    if not target_sha:
        return False
    try:
        from hermes_cli.update_receipt import collect_fleet_versions, row_is_external
        fleet = collect_fleet_versions()
    except Exception as exc:
        logger.debug("Fleet probe failed; keeping fleet-restart-pending marker: %s", exc)
        return False
    if not fleet or (not expected_sha and all(row_is_external(row) for row in fleet)):
        if owed is not None or not expected_sha:
            # Absence cannot prove recovery of the recorded inventory / unnamed code; a fleet
            # whose every row serves ANOTHER checkout root is absence too, not evidence.
            return False
        return _fleet._discharge_gatewayless_marker(checkout_sha, expected_sha)
    covered = _fleet._fleet_covered_gateways(fleet)
    if covered is None:
        return False  # unidentified runtime: the matrix cannot vouch for it
    for row in fleet:
        if row_is_external(row):
            continue
        if row.get("state") != "current" or str(row.get("code_sha")) != target_sha:
            return False  # stale / down / unknown-identity row still owes the restart
    owed = _fleet._void_expired_owed_rows(owed, json.loads(fields.get("inventory", "null")))
    if owed is not None and not owed - {_fleet._UNMAPPED_GATEWAY} <= covered:
        return False  # A gateway this marker owns is absent (down) or unidentifiable.
    if owed and _fleet._UNMAPPED_GATEWAY in owed and not (_fleet._fleet_covered_gateways(
            [row for row in fleet if not row_is_external(row)]) or set()) - owed:
        # An unmapped stopped gateway has no identity to match, so only a local gateway that no
        # mapped owed one explains can be its successor; another checkout's gateway never is.
        return False
    _fleet._clear_fleet_restart_pending_marker()
    logger.debug(
        "Fleet-restart-pending marker discharged: %d gateway(s) already serve %s",
        len(fleet), target_sha[:10],
    )
    return True
