# house: t_08f15124 — a card held by active_pr must never sit in ready silently
"""PR-hold resolution tests: merged/closed releases (C), auto-route to review (B),
timeout escalation (D).

The guard (``check_respawn_guard`` step 4, ``active_pr``) stays a pure DB policy;
these tests exercise the dispatcher-side handler ``pr_hold`` that consults the
PR's live GitHub state and breaks the ready-forever hold. GitHub reads are
stubbed through the handler's own module attributes (``read_pr_state`` /
``read_ci_state``) so no test touches the network.

Trigger case reproduced verbatim (t_c5701324): a worker posts a PR comment, the
card self-blocks, the wait clears, the card is unblocked to ``ready`` — and must
reach ``review`` on its own (or a visible block under D), never a silent hold.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_db_dispatch import pr_hold
from hermes_cli.pr_pipeline import PipelineError


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HERMES_HOME with an empty kanban DB, handler cache cold."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    pr_hold._PR_CACHE.clear()
    kb.init_db()
    return home


def _config(monkeypatch: pytest.MonkeyPatch, **pr_hold_cfg) -> None:
    """Real profile presence; ``kanban.pr_hold`` block exactly as configured."""
    import hermes_cli.config as cfgmod
    import hermes_cli.profiles as profmod

    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    cfg = {"kanban": {"review_dispatch": True, "pr_hold": dict(pr_hold_cfg)}}
    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: cfg)


def _stub_prs(monkeypatch: pytest.MonkeyPatch, states: dict) -> None:
    """``states[(repo, number)]``: a PR dict, or an Exception to raise."""

    def fake_read(repo: str, number: int) -> dict:
        value = states[(repo, number)]
        if isinstance(value, BaseException):
            raise value
        return dict(value)

    monkeypatch.setattr(pr_hold, "read_pr_state", fake_read)


def _stub_ci(monkeypatch: pytest.MonkeyPatch, state: str,
             non_green: tuple = ()) -> None:
    monkeypatch.setattr(pr_hold, "read_ci_state",
                        lambda repo, sha: (state, list(non_green)))


def _fake_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kbd, "_default_spawn",
                        lambda task, workspace, board=None: 999001)


def _status(conn, tid: str) -> str:
    return conn.execute(
        "SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()["status"]


def _events(conn, tid: str, kind: str):
    rows = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind = ? "
        "ORDER BY id", (tid, kind)).fetchall()
    return [(r["kind"], json.loads(r["payload"]) if r["payload"] else None)
            for r in rows]


def _bodies(conn, tid: str) -> str:
    return "\n".join(
        r["body"] for r in conn.execute(
            "SELECT body FROM task_comments WHERE task_id = ? ORDER BY id",
            (tid,)))


# ---------------------------------------------------------------------------
# Control: an open PR still holds (the guard's original purpose survives)
# ---------------------------------------------------------------------------

def test_open_pr_with_defaults_still_holds(kanban_home, monkeypatch) -> None:
    """Kill-switch default-ON with default windows: an open PR holds exactly
    like before — no release, no route, no block. The control that the fix did
    not disarm the guard."""
    _config(monkeypatch)
    _stub_prs(monkeypatch, {("acme/ctl", 7): {"status": "open", "head": "a" * 40}})
    _stub_ci(monkeypatch, "success")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="held", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/ctl/pull/7")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert dict(res.respawn_guarded).get(tid) == "active_pr"
        assert tid not in [s[0] for s in res.spawned]
        assert _status(conn, tid) == "ready"
        assert _events(conn, tid, "review_requested") == []
        assert _events(conn, tid, "blocked") == []


# ---------------------------------------------------------------------------
# C — PR-state awareness
# ---------------------------------------------------------------------------

def test_merged_pr_lifts_the_hold(kanban_home, monkeypatch) -> None:
    """Merged PR: the duplicate-PR risk is gone, the card spawns again (the
    t_3136d80f false-hold family — 431 holds on a merged PR)."""
    _config(monkeypatch)
    _stub_prs(monkeypatch, {("acme/mrg", 8): {"status": "merged", "head": "b" * 40}})
    _fake_spawn(monkeypatch)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="merged pr", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/mrg/pull/8")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert tid in [s[0] for s in res.spawned]
        assert dict(res.respawn_guarded).get(tid) is None
        assert _status(conn, tid) == "running"


def test_closed_unmerged_pr_lifts_the_hold(kanban_home, monkeypatch) -> None:
    """Closed unmerged: the worker may open a fresh PR, so the hold lifts."""
    _config(monkeypatch)
    _stub_prs(monkeypatch, {("acme/cls", 9): {"status": "closed", "head": "c" * 40}})
    _fake_spawn(monkeypatch)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="closed pr", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/cls/pull/9")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert tid in [s[0] for s in res.spawned]
        assert _status(conn, tid) == "running"


def test_unreadable_pr_keeps_the_hold(kanban_home, monkeypatch) -> None:
    """Fail closed: an unreadable PR (no token / API down) never lifts the
    hold, and even with the route window open it does not fabricate a review
    handoff off a state it could not verify."""
    _config(monkeypatch, route_after_s=0, escalate_after_s=10 ** 9)
    _stub_prs(monkeypatch, {("acme/unr", 10): PipelineError("GitHub refused")})
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="unreadable pr", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/unr/pull/10")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert dict(res.respawn_guarded).get(tid) == "active_pr"
        assert _status(conn, tid) == "ready"
        assert _events(conn, tid, "review_requested") == []


def test_kill_switch_disables_the_handler(kanban_home, monkeypatch) -> None:
    """``kanban.pr_hold.enabled: false`` restores the pure guard: even a merged
    PR holds, and no GitHub read happens at all."""
    _config(monkeypatch, enabled=False)
    calls = []

    def never_read(repo, number):
        calls.append((repo, number))
        return {"status": "merged", "head": "d" * 40}

    monkeypatch.setattr(pr_hold, "read_pr_state", never_read)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="dark", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/dark/pull/12")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert dict(res.respawn_guarded).get(tid) == "active_pr"
        assert _status(conn, tid) == "ready"
        assert calls == []


# ---------------------------------------------------------------------------
# B — route an orphaned PR to review (the t_c5701324 sequence)
# ---------------------------------------------------------------------------

def test_self_blocked_card_with_green_pr_routes_to_review(
    kanban_home, monkeypatch,
) -> None:
    """The trigger case, step for step: PR comment, worker self-block, the
    wait clears (parent work done), unblock to ready. From ``ready`` the card
    must reach ``review`` on the dispatcher's own hands — synthesized
    ``review_requested`` naming the PR, head sha and CI — with no human step
    and no silent-hold tick."""
    _config(monkeypatch, route_after_s=0)
    head = "e" * 40
    _stub_prs(monkeypatch, {("acme/seq", 11): {"status": "open", "head": head}})
    _stub_ci(monkeypatch, "success")
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="deploy parent", assignee="ops")
        tid = kb.create_task(conn, title="merge step", assignee="worker")
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None
        kb.add_comment(
            conn, tid, author="worker",
            body="Opened https://github.com/acme/seq/pull/11 — code complete, "
                 "green pipeline. Blocking on the parent merge.",
        )
        assert kb.block_task(conn, tid, reason="waiting on parent merge",
                             kind="dependency") is True
        # The parent's own work completes; the operator unblocks to ready.
        kb.add_comment(conn, parent, "ops", "deliverable: none")
        assert kb.complete_task(conn, parent, result="deployed") is not False
        assert kb.unblock_task(conn, tid) is True
        assert _status(conn, tid) == "ready"

        res = kbd.dispatch_once(conn, dry_run=False)
        assert tid not in [s[0] for s in res.spawned]
        assert _status(conn, tid) == "review"
        # The card never sat held: no respawn_guarded tick exists at all.
        assert _events(conn, tid, "respawn_guarded") == []

        requested = _events(conn, tid, "review_requested")
        assert requested, "auto-route must synthesize the review handoff"
        payload = requested[-1][1]
        assert payload["reviewer"] == "principal-engineer"
        assert "auto-routed" in (payload["summary"] or "")
        # The hand-off comment names the PR URL and the head sha it rode.
        bodies = _bodies(conn, tid)
        assert "https://github.com/acme/seq/pull/11" in bodies
        assert head in bodies


def test_hold_clock_counts_guard_events_and_routes_after_the_window(
    kanban_home, monkeypatch,
) -> None:
    """The clock is the oldest ``respawn_guarded{active_pr}`` event after the
    newest PR comment: inside the window the hold is silent as before; once the
    persisted events age past ``route_after_s`` the next tick routes."""
    _config(monkeypatch, route_after_s=60)
    _stub_prs(monkeypatch, {("acme/clk", 13): {"status": "open", "head": "f" * 40}})
    _stub_ci(monkeypatch, "success")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="aging hold", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/clk/pull/13")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert dict(res.respawn_guarded).get(tid) == "active_pr"
        assert _status(conn, tid) == "ready"
        assert len(_events(conn, tid, "respawn_guarded")) == 1

        # Time passes: backdate the PR comment AND the persisted hold events
        # together, as if the whole hold started two minutes ago. (Events
        # older than the newest PR comment do NOT age the clock — a stale
        # hold from a previous PR must not route a fresh one.)
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE task_events SET created_at = created_at - 120 "
                "WHERE task_id = ? AND kind = 'respawn_guarded'", (tid,))
            conn.execute(
                "UPDATE task_comments SET created_at = created_at - 120 "
                "WHERE task_id = ?", (tid,))
        res = kbd.dispatch_once(conn, dry_run=False)
        assert _status(conn, tid) == "review"
        assert _events(conn, tid, "review_requested")


def test_ci_red_does_not_route(kanban_home, monkeypatch) -> None:
    """B's precondition is CI green at head. A red pipeline keeps the hold
    (escalation is D's job, tested below) — a red PR must not land on a
    reviewer."""
    _config(monkeypatch, route_after_s=0, escalate_after_s=10 ** 9)
    _stub_prs(monkeypatch, {("acme/red", 14): {"status": "open", "head": "0" * 40}})
    _stub_ci(monkeypatch, "failure", non_green=("ci/woodpecker/manual/gate",))
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="red pr", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/red/pull/14")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert dict(res.respawn_guarded).get(tid) == "active_pr"
        assert _status(conn, tid) == "ready"
        assert _events(conn, tid, "review_requested") == []


# ---------------------------------------------------------------------------
# B attribution (t_9dbdf1af): the auto-route books NO run under a real profile
# ---------------------------------------------------------------------------

def _runs(conn, tid: str):
    return conn.execute(
        "SELECT profile, outcome, started_at, ended_at, metadata FROM task_runs "
        "WHERE task_id = ? ORDER BY id", (tid,)).fetchall()


def _orphan_green_pr_card(conn, repo: str, number: int):
    """Worker claimed, posted the PR comment, blocked on the parent; parent
    done; unblocked to ready — the t_c5701324 shape at the route instant."""
    parent = kb.create_task(conn, title="deploy parent", assignee="ops")
    tid = kb.create_task(conn, title="merge step", assignee="worker")
    assert kb.claim_task(conn, tid) is not None
    kb.add_comment(conn, tid, author="worker",
                   body=f"Opened https://github.com/{repo}/pull/{number} — done.")
    assert kb.block_task(conn, tid, reason="waiting on parent", kind="dependency") is True
    kb.add_comment(conn, parent, "ops", "deliverable: none")
    assert kb.complete_task(conn, parent, result="deployed") is not False
    assert kb.unblock_task(conn, tid) is True
    return tid


def test_auto_route_books_no_zero_second_run_under_a_real_profile(
    kanban_home, monkeypatch,
) -> None:
    """The t_5f1679d2 fabrication: the synthesized review_requested run was
    authored by the card's assignee (the deployer seat, profile ops — runs
    2709/2755, started_at == ended_at), so a later reader had to decode the
    0-second signature to avoid treating it as an attempted merge. The route is
    the DISPATCHER's act: book it dispatcher-origin with an explicit synthetic
    flag, never under a profile that never executed."""
    _config(monkeypatch, route_after_s=0)
    head = "a1" * 20
    _stub_prs(monkeypatch, {("acme/attr", 21): {"status": "open", "head": head}})
    _stub_ci(monkeypatch, "success")
    with kbc.connect() as conn:
        tid = _orphan_green_pr_card(conn, "acme/attr", 21)
        real_before = {r["profile"] for r in _runs(conn, tid) if r["outcome"] == "review_requested"}
        kbd.dispatch_once(conn, dry_run=False)
        assert _status(conn, tid) == "review"
        routed = [r for r in _runs(conn, tid) if r["outcome"] == "review_requested"][-1]
        # Dispatcher-origin, explicitly synthetic — not the assignee's name.
        assert routed["profile"] == "dispatcher"
        assert "worker" not in {r["profile"] for r in _runs(conn, tid)
                                if r["outcome"] == "review_requested"} - real_before
        meta = json.loads(routed["metadata"] or "{}")
        assert meta.get("synthetic") is True
        assert meta.get("origin") == "dispatcher.pr_hold_auto_route"
        # The handoff event keeps its provenance so request_changes still
        # routes back to the implementer; only the RUN attribution changed.
        requested = _events(conn, tid, "review_requested")
        payload = requested[-1][1] if requested else None
        assert payload and payload["implementer"] == "worker"
        assert payload["reviewer"] == "principal-engineer"


def test_real_request_review_still_books_the_acting_profile(kanban_home, monkeypatch) -> None:
    """Control: the worker's own hand-off remains attributed to its real run —
    the synthetic marking is scoped to the dispatcher's synthesized route."""
    _config(monkeypatch)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="honest handoff", assignee="worker")
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None
        kb.add_comment(conn, tid, "worker", "deliverable: none")
        assert kb.request_review(
            conn, tid, summary="done + verified", reviewer="principal-engineer",
            expected_run_id=claimed.current_run_id,
        ) is True
        run = kb.latest_run(conn, tid)
        assert run is not None
        assert run.outcome == "review_requested" and run.profile == "worker"
        raw = run.metadata
        meta = json.loads(raw) if isinstance(raw, str) else (raw or {})
        assert "synthetic" not in meta


# ---------------------------------------------------------------------------
# D — visible escalation when routing cannot happen
# ---------------------------------------------------------------------------

def test_timeout_escalates_to_a_visible_block(kanban_home, monkeypatch,
                                              caplog) -> None:
    """Open PR, CI red, both windows elapsed: B cannot route, so D blocks the
    card ``needs_input`` with the PR named in the reason and emits one
    ``heal_pr_hold`` WARNING on the healer digest logger."""
    _config(monkeypatch, route_after_s=0, escalate_after_s=0)
    _stub_prs(monkeypatch, {("acme/esc", 15): {"status": "open", "head": "1" * 40}})
    _stub_ci(monkeypatch, "failure", non_green=("ci/woodpecker/manual/gate",))
    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        with kbc.connect() as conn:
            tid = kb.create_task(conn, title="stuck red", assignee="worker")
            kb.add_comment(conn, tid, "worker",
                           "Opened https://github.com/acme/esc/pull/15")
            kbd.dispatch_once(conn, dry_run=False)
            blocked = _events(conn, tid, "blocked")
            status = _status(conn, tid)
    assert status == "blocked"
    assert blocked and blocked[-1][1]["kind"] == "needs_input"
    reason = blocked[-1][1]["reason"] or ""
    assert "active_pr" in reason
    assert "acme/esc" in reason
    # The reason deliberately carries no raw PR URL: a URL-comment would reset
    # the hold clock on every escalation, so the stall re-arms instantly.
    assert "github.com/acme/esc/pull/15" not in reason
    assert any("heal_pr_hold" in r.getMessage() and "action=escalated" in r.getMessage()
               for r in caplog.records)


def test_unreadable_pr_also_escalates(kanban_home, monkeypatch, caplog) -> None:
    """The D backstop also catches the can't-even-read-the-PR shape (no token,
    private repo, API down): visible block, not silence."""
    _config(monkeypatch, route_after_s=0, escalate_after_s=0)
    _stub_prs(monkeypatch, {("acme/esc2", 16): PipelineError("no token")})
    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        with kbc.connect() as conn:
            tid = kb.create_task(conn, title="dark hold", assignee="worker")
            kb.add_comment(conn, tid, "worker",
                           "Opened https://github.com/acme/esc2/pull/16")
            kbd.dispatch_once(conn, dry_run=False)
            status = _status(conn, tid)
    assert status == "blocked"
    assert any("heal_pr_hold" in r.getMessage() for r in caplog.records)


def test_failed_read_logs_its_cause_not_just_the_sentinel(caplog) -> None:
    """t_bc8e2598: the 17 h blackout's only signal was the bare `unreadable`
    sentinel on every PR card. The cached UNREADABLE must now ride one WARNING
    naming the failing read and the exception — and the failure stays cached, so
    the log cannot flood past one line per PR per TTL window."""
    pr_hold._PR_CACHE.clear()
    caplog.set_level(logging.WARNING, logger="hermes.kanban.healer")
    probes = []

    def boom():
        probes.append(1)
        raise PipelineError("GET /repos/acme/cause/pulls/99: HTTP 404"
                            " — repo private without a token, or PR/commit gone")

    assert pr_hold._cached("pr", ("acme/cause", 99), boom) is None
    assert pr_hold._cached("pr", ("acme/cause", 99), boom) is None
    lines = [r.getMessage() for r in caplog.records
             if "heal_pr_hold" in r.getMessage() and "read" in r.getMessage()]
    assert any("kind=pr" in line and "acme/cause/99" in line
               and "PipelineError" in line for line in lines)
    assert len(probes) == 1  # the None is cached: no re-probe inside the TTL


# ---------------------------------------------------------------------------
# dry_run reports intent, writes nothing
# ---------------------------------------------------------------------------

def test_dry_run_routes_nothing(kanban_home, monkeypatch) -> None:
    """Even with every precondition met, a dry run must not move the card,
    comment, or block it (the dispatcher's dry-run contract)."""
    _config(monkeypatch, route_after_s=0, escalate_after_s=0)
    _stub_prs(monkeypatch, {("acme/dr", 17): {"status": "open", "head": "2" * 40}})
    _stub_ci(monkeypatch, "success")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="dry", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/dr/pull/17")
        res = kbd.dispatch_once(conn, dry_run=True)
        assert _status(conn, tid) == "ready"
        assert dict(res.respawn_guarded).get(tid) == "active_pr"
        assert _events(conn, tid, "review_requested") == []
        assert _events(conn, tid, "blocked") == []


# ---------------------------------------------------------------------------
# No-CI repos (t_7c616cfd): the reviewer attestation is green at head
# ---------------------------------------------------------------------------

_NO_CI_HEAD = "9" * 40


def _stub_attestation(monkeypatch: pytest.MonkeyPatch, values: dict) -> None:
    """``values[(repo, number)]``: an ``(attested, evidence)`` tuple, or an
    Exception to raise (the UNREADABLE shape)."""

    def fake_read(repo: str, number: int, head: str):
        value = values[(repo, number)]
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(pr_hold, "read_attestation_state", fake_read)


def test_no_ci_repo_orphan_routes_on_attestation(kanban_home, monkeypatch) -> None:
    """A dead worker's open PR on a no-CI-list repo routes to review when the
    attestation is present — the CI silence that used to hold it forever does
    not (the permanent t_28a431d3 shape this card closes)."""
    _config(monkeypatch, route_after_s=0, no_ci_repos=["acme/noci"])
    _stub_prs(monkeypatch, {("acme/noci", 21): {"status": "open", "head": _NO_CI_HEAD}})
    _stub_ci(monkeypatch, "pending", ("still-pending",))  # no CI posts anything now
    _stub_attestation(monkeypatch,
                      {("acme/noci", 21): (True, [
                          "attestation in comment by principal-engineer "
                          "(artifact: issue comment, no review state) names this head"])})
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="no-ci orphan", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/noci/pull/21")
        kbd.dispatch_once(conn, dry_run=False)
        assert _status(conn, tid) == "review"
        assert _events(conn, tid, "review_requested") != []
        bodies = _bodies(conn, tid)
        assert "attestation" in bodies.lower()
        assert _NO_CI_HEAD in bodies
        # F2 (round 1): the synthesized handoff names WHO/WHAT satisfied the
        # leg — author login and artifact kind ride in the evidence.
        assert "by principal-engineer" in bodies
        assert "artifact: issue comment" in bodies


def test_no_ci_repo_without_attestation_keeps_holding(kanban_home, monkeypatch) -> None:
    """Absence of an attestation keeps the hold — fail closed is the default
    posture even on a repo with no CI (never "no news is good news")."""
    _config(monkeypatch, route_after_s=0, escalate_after_s=10 ** 9,
            no_ci_repos=["acme/noci2"])
    _stub_prs(monkeypatch, {("acme/noci2", 22): {"status": "open", "head": "1" * 40}})
    _stub_ci(monkeypatch, "pending")
    _stub_attestation(monkeypatch, {("acme/noci2", 22): (False, ["attestation absent"])})
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="no-ci unattested", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/noci2/pull/22")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert _status(conn, tid) == "ready"
        assert dict(res.respawn_guarded).get(tid) == "active_pr"
        assert _events(conn, tid, "review_requested") == []
        assert _events(conn, tid, "blocked") == []


def test_no_ci_repo_attestation_unreadable_keeps_holding(kanban_home, monkeypatch) -> None:
    """An attestation read that cannot be established holds the card: fail
    closed on silence AND on failure, never route on a fact we could not read."""
    _config(monkeypatch, route_after_s=0, escalate_after_s=10 ** 9,
            no_ci_repos=["acme/noci3"])
    _stub_prs(monkeypatch, {("acme/noci3", 23): {"status": "open", "head": "3" * 40}})
    _stub_attestation(monkeypatch,
                      {("acme/noci3", 23): PipelineError("simulated: reviews down")})
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="no-ci unreadable", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/noci3/pull/23")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert _status(conn, tid) == "ready"
        assert dict(res.respawn_guarded).get(tid) == "active_pr"
        assert _events(conn, tid, "review_requested") == []


def test_ci_repo_unaffected_by_other_repos_no_ci_entry(kanban_home, monkeypatch) -> None:
    """The llmbox promise: a CI repo merges on REAL green CI even while another
    repo sits on the no-CI list — no global loosening anywhere."""
    _config(monkeypatch, route_after_s=0, no_ci_repos=["acme/noci"])
    _stub_prs(monkeypatch, {("acme/ci1", 24): {"status": "open", "head": "4" * 40}})
    _stub_ci(monkeypatch, "success")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ci repo still routes on green", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/ci1/pull/24")
        kbd.dispatch_once(conn, dry_run=False)
        assert _status(conn, tid) == "review"
        assert "attestation" not in _bodies(conn, tid).lower()


def test_ci_repo_still_refused_on_silence_with_no_ci_list(kanban_home, monkeypatch) -> None:
    """And the refusal half: a CI repo with pending/silent checks keeps holding
    exactly as before, no-CI list configured or not."""
    _config(monkeypatch, route_after_s=0, escalate_after_s=10 ** 9,
            no_ci_repos=["acme/noci"])
    _stub_prs(monkeypatch, {("acme/ci2", 25): {"status": "open", "head": "5" * 40}})
    _stub_ci(monkeypatch, "pending", ("ci/woodpecker/manual/gate",))
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ci repo holds", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/ci2/pull/25")
        res = kbd.dispatch_once(conn, dry_run=False)
        assert _status(conn, tid) == "ready"
        assert dict(res.respawn_guarded).get(tid) == "active_pr"


def test_no_ci_repo_escalation_names_the_attestation(kanban_home, monkeypatch) -> None:
    """Escalation (D) on a no-CI repo must tell a human the attestation form —
    telling them to wait for CI green would send them chasing a ghost."""
    _config(monkeypatch, route_after_s=10 ** 9, escalate_after_s=0,
            no_ci_repos=["acme/noci4"])
    _stub_prs(monkeypatch, {("acme/noci4", 26): {"status": "open", "head": "6" * 40}})
    _stub_attestation(monkeypatch, {("acme/noci4", 26): (False, ["attestation absent"])})
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="no-ci escalation", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/noci4/pull/26")
        kbd.dispatch_once(conn, dry_run=False)
        blocked = _events(conn, tid, "blocked")
        assert blocked != []
        reason = blocked[0][1].get("reason", "")
        assert "attestation" in reason.lower()
        assert "acme/noci4" in reason


# ---------------------------------------------------------------------------
# t_bbb9bbc6 — the guard phase must run even when the host spawn budget froze
# the tick's spawns (2026-12-11 incident: island board silent 10:30-10:50 UTC,
# zero respawn_guarded events, zero heal_pr_hold lines, every tick frozen).
# ---------------------------------------------------------------------------

def _spawn_recorder(spawns: list):
    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42
    return fake_spawn


def _fill_host_budget(conn, assignee: str = "worker") -> str:
    """One claimed (running) card spends a host budget of 1: every later
    tick answers ``may_spawn=False`` until a slot frees."""
    busy = kb.create_task(conn, title="busy", assignee=assignee)
    assert kb.claim_task(conn, busy) is not None
    return busy


def test_frozen_tick_routes_pr_hold_with_zero_spawn_budget(
    kanban_home, monkeypatch, caplog,
) -> None:
    """The acceptance cell, replaying the 2026-12-11 incident: host at
    ``max_in_progress`` (zero spawn slots) with an ``active_pr``-held ready
    card whose PR is open + CI green. PR-hold resolution is a hand-off that
    spawns nothing, so the frozen tick must still route the card to review
    (``heal_pr_hold action=routed``) and spawn NOTHING. Before the fix the
    tick returned at the spawn-budget gate, before the ready lane was even
    read — the manual ``resolve_pr_hold`` that rescued the incident card is
    exactly the call this tick must now make itself."""
    _config(monkeypatch, route_after_s=0)
    head = "b" * 40
    _stub_prs(monkeypatch, {("acme/frz", 21): {"status": "open", "head": head}})
    _stub_ci(monkeypatch, "success")
    spawns: list = []
    with caplog.at_level(logging.WARNING, logger="hermes.kanban.healer"):
        with kbc.connect() as conn:
            _fill_host_budget(conn)
            tid = kb.create_task(conn, title="held at frozen tick",
                                 assignee="worker")
            kb.add_comment(conn, tid, "worker",
                           "Opened https://github.com/acme/frz/pull/21")
            plain = kb.create_task(conn, title="ready but spawnless",
                                   assignee="worker")
            res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(spawns),
                                    max_in_progress=1, dry_run=False)
            status = _status(conn, tid)
            plain_status = _status(conn, plain)
            requested = _events(conn, tid, "review_requested")
    # Zero spawn budget held: nothing spawned, nothing claimed.
    assert not spawns and not res.spawned
    # ...yet the hand-off that spawns nothing went through.
    assert status == "review"
    assert requested, "frozen tick must still synthesize the review hand-off"
    assert requested[-1][1]["reviewer"] == "principal-engineer"
    assert any("heal_pr_hold" in r.getMessage() and "action=routed" in r.getMessage()
               for r in caplog.records)
    # A spawn would have been the only way to move the plain ready card —
    # zero slots must stay zero slots.
    assert plain_status == "ready"
    assert plain not in [s[0] for s in res.spawned]


def test_frozen_tick_records_hold_clock_and_routes_nothing(
    kanban_home, monkeypatch,
) -> None:
    """Control cell for the same frozen tick: inside the route window the
    pass holds exactly like an unfrozen tick — the ``respawn_guarded`` event
    (the hold clock) is still written once, the result bucket still says
    ``active_pr``, and still nothing spawns. Deferred, not dropped — and not
    double-evaluated either: exactly ONE clock event per frozen tick."""
    _config(monkeypatch, route_after_s=3600, escalate_after_s=3600)
    _stub_prs(monkeypatch, {("acme/frz2", 22): {"status": "open", "head": "c" * 40}})
    _stub_ci(monkeypatch, "success")
    spawns: list = []
    with kbc.connect() as conn:
        _fill_host_budget(conn)
        tid = kb.create_task(conn, title="held inside window", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/frz2/pull/22")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(spawns),
                                max_in_progress=1, dry_run=False)
        assert dict(res.respawn_guarded).get(tid) == "active_pr"
        assert _status(conn, tid) == "ready"
        assert len(_events(conn, tid, "respawn_guarded")) == 1
        assert not spawns and not res.spawned


def test_fanout_mode_zero_budget_still_routes_pr_hold(
    kanban_home, monkeypatch,
) -> None:
    """The other freeze shape (fan-out on, merely busy host): ``may_spawn``
    is False but the tick PROCEEDS with budget 0, and the queue loop skips
    every ready row (they ride the ``continue``, not the guard). The routing
    pass is gated on ``may_spawn``, not on ``proceed``, so this shape routes
    too instead of keeping the ready lane dark."""
    from hermes_cli import config as cfgmod
    from hermes_cli import review_fanout as rf
    from hermes_cli.kanban_db_dispatch import review_fanout_lane

    cfg = dict(rf.DEFAULTS, enabled=True)
    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: {
        "kanban": {"review_dispatch": True, "pr_hold": {"route_after_s": 0}}})
    import hermes_cli.profiles as profmod
    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda *a, **k: "unknown")
    monkeypatch.setattr(rf, "fanout_enabled", lambda *a, **k: True)
    monkeypatch.setattr(rf, "fanout_config", lambda *a, **k: cfg)
    monkeypatch.setattr(review_fanout_lane, "run_auditor_tick",
                        lambda *a, **k: None)
    _stub_prs(monkeypatch, {("acme/frz3", 23): {"status": "open", "head": "d" * 40}})
    _stub_ci(monkeypatch, "success")
    spawns: list = []
    with kbc.connect() as conn:
        _fill_host_budget(conn)
        tid = kb.create_task(conn, title="held, fan-out frozen", assignee="worker")
        kb.add_comment(conn, tid, "worker",
                       "Opened https://github.com/acme/frz3/pull/23")
        res = kbd.dispatch_once(conn, spawn_fn=_spawn_recorder(spawns),
                                max_in_progress=1, dry_run=False)
        assert _status(conn, tid) == "review"
        assert not spawns and not res.spawned
