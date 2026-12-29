"""The op-cap fold conserves every op-keyed family (card t_ab75162e).

``_fold_op_into_unmatched_locked`` promises "merge every series of ``victim`` ...
so all totals stay conserved". When ``_DISPATCH_WAIT`` was added (t_e93030ef) the
fold sweep kept its four-table tuple and the new sibling stayed behind: past the
cap, a victim's wait rows kept exporting under the victim label — two families'
worth of dead-label series past the cardinality ceiling, and a broken conservation
contract. The parametrization below is per-table on purpose: the omission of ONE
table reddens exactly ONE parameter, so neither a regression nor a future
half-swept family can hide.

The turn-leg family (t_e4c49984) is deliberately NOT part of the sweep: its key is
``(leg, profile, model, surface)`` — there is no op in it — and it folds on its own
``_LEG_COMBO_CAP`` into the ``other`` combo. The last test pins that separation:
it seeds a turn-leg row whose MODEL string equals the fold victim's op name, so
anyone who "completes" the sweep tuple by adding ``_TURN_LEG`` reddens here instead
of silently rewriting model labels in production.
"""

import pytest

import perf_metrics

# Identity source mirrors test_dispatch_wait.py: cgroup placement -> proc="gateway".
_GATEWAY_CGROUP = ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
                   "hermes-gateway.service")

PROTO = "ws"
SURFACE = "tui_gateway.rpc"
VICTIM = "op.victim"          # doubles as a turn-leg MODEL name in the trap test
FILLER_A = "op.filler.a"
FILLER_B = "op.filler.b"
NEWCOMER = "op.newcomer"


@pytest.fixture
def metrics(monkeypatch, tmp_path):
    """Fresh registry per test, writer thread suppressed; proc="gateway" identity."""
    cgroup = tmp_path / "cgroup.txt"
    cgroup.write_text(_GATEWAY_CGROUP + "\n", encoding="utf-8")
    monkeypatch.setattr(perf_metrics, "_CGROUP_PATH", str(cgroup))
    perf_metrics.reset()
    monkeypatch.setattr(perf_metrics, "_writer_started", True)
    yield perf_metrics
    perf_metrics.reset()


def _seed_request(pm, op):
    pm.observe(kind="request", proto=PROTO, surface=SURFACE, op=op, status=200, ms=100.0)


def _seed_dispatch_wait(pm, op):
    pm.observe(kind="dispatch-wait", proto=PROTO, surface=SURFACE, op=op, status=200,
               ms=50.0)


def _seed_stream_total(pm, op):
    pm.observe(kind="stream", proto=PROTO, surface=SURFACE, op=op, status=200, ms=900.0)


def _seed_stream_ttfb(pm, op):
    pm.observe(kind="stream", proto=PROTO, surface=SURFACE, op=op, status=200,
               ttfb_ms=100.0)


def _seed_stream_frames(pm, op):
    pm.observe(kind="stream", proto=PROTO, surface=SURFACE, op=op, status=200, frames=7)


# (parameter id, table attr, seeder) — every family whose key carries op at index 2.
OP_TABLES = (
    ("request", "_REQUEST", _seed_request),
    ("dispatch_wait", "_DISPATCH_WAIT", _seed_dispatch_wait),
    ("stream_total", "_STREAM_TOTAL", _seed_stream_total),
    ("stream_ttfb", "_STREAM_TTFB", _seed_stream_ttfb),
    ("stream_frames", "_STREAM_FRAMES", _seed_stream_frames),
)
KEY = (PROTO, SURFACE)          # table key prefix shared by victim and unmatched rows
ALL_TABLE_ATTRS = tuple(a for _, a, _ in OP_TABLES)


def _fill_cap_slots(pm):
    """Two established ops so the cap is reached by the victim's admission math."""
    for _ in range(3):
        _seed_request(pm, FILLER_A)
    for _ in range(2):
        _seed_request(pm, FILLER_B)


def _totals(table):
    """(count, sum, bucket total) summed over every row of a histogram table."""
    return (sum(r[0] for r in table.values()),
            sum(r[1] for r in table.values()),
            sum(sum(r[2:]) for r in table.values()))


@pytest.mark.parametrize("name,attr,seed", OP_TABLES,
                         ids=[p[0] for p in OP_TABLES])
def test_op_cap_fold_sweeps_every_op_keyed_family(metrics, name, attr, seed):
    """Seed victim + unmatched rows in one family, trip the cap, and prove the
    victim's series moved — no victim-keyed rows survive ANY table, and the
    family's totals are conserved into the unmatched row."""
    pm = metrics
    pm._OP_CAP = 3
    table = getattr(pm, attr)

    _fill_cap_slots(pm)
    seed(pm, VICTIM)                       # victim: the lowest count (1)
    seed(pm, pm.UNMATCHED)                 # same-shape fold target already exists
    victim_row = list(table[KEY + (VICTIM, "ok")])
    unmatched_row = list(table[KEY + (pm.UNMATCHED, "ok")])
    before = {a: _totals(getattr(pm, a)) for a in ALL_TABLE_ATTRS}
    assert pm._FOLDED_OPS == 0

    # Trigger: event-count for a newcomer op reaches the cap and fires the fold
    # WITHOUT bumping any histogram family, so every before-total must still hold.
    pm.observe(kind="event-count", proto=PROTO, surface=SURFACE, op=NEWCOMER)

    assert pm._FOLDED_OPS == 1
    # (a) no victim-keyed row survives in ANY op-keyed table (or the events counter).
    for other in ALL_TABLE_ATTRS + ("_EVENTS",):
        survivors = [k for k in getattr(pm, other) if VICTIM in k]
        assert not survivors, (other, survivors)
    # (b) conservation: the family's aggregate is untouched by a pure fold...
    assert _totals(table) == before[attr]
    # ...and the unmatched row absorbed the victim exactly (count, sum, all buckets).
    merged = list(table[KEY + (pm.UNMATCHED, "ok")])
    assert merged == [victim_row[i] + unmatched_row[i] for i in range(len(victim_row))]
    # the fold made room and the newcomer was admitted (the cap did not just refuse)
    assert pm._EVENTS[(PROTO, SURFACE, NEWCOMER)] == 1
    assert VICTIM not in pm._OP_TOTALS and NEWCOMER in pm._OP_TOTALS


def test_op_cap_fold_never_rewrites_turn_leg_model_labels(metrics):
    """The turn-leg table has NO op axis; the op-cap fold must leave it byte-intact.

    This is the anti-"complete-the-tuple" tripwire (card t_ab75162e): the model
    string is deliberately the victim op's name, so a sweep that adds ``_TURN_LEG``
    to the op fold would match this row at key index 2 and rewrite the MODEL label
    to "unmatched". Green on pre-fix AND fixed bytes (the omission there is benign);
    red on any build that sweeps it.
    """
    pm = metrics
    pm._OP_CAP = 3
    pm.observe_turn_leg(leg="worker_spawn", seconds=2.0, profile="p1", model=VICTIM,
                        surface=SURFACE)
    pm.observe_turn_leg(leg="worker_spawn", seconds=8.0, profile="p2", model="model-b",
                        surface=SURFACE)

    _fill_cap_slots(pm)
    _seed_request(pm, VICTIM)              # lowest count -> the fold victim
    before = {k: list(v) for k, v in pm._TURN_LEG.items()}

    pm.observe(kind="event-count", proto=PROTO, surface=SURFACE, op=NEWCOMER)

    assert pm._FOLDED_OPS == 1             # the fold really fired
    assert {k: list(v) for k, v in pm._TURN_LEG.items()} == before
    assert not any(pm.UNMATCHED in k for k in pm._TURN_LEG)
