"""Per-leg turn-build metrics (t_e4c49984): the leg histogram contract.

The card's deliverable is visibility into "build the turn": the wait between a message
landing and the model's first token, split per leg. Pinned here:

  (a) one observation per leg per turn on ``hermes_perf_turn_leg_seconds``, labelled
      exactly ``leg``/``profile``/``model``/``surface``/``proc`` — NO session label;
  (b) the leg name is a CLOSED set: an unrecognised name folds to ``leg="other"`` and
      never mints a new series (a typo must not be a cardinality incident);
  (c) the bucket ladder reaches past 300 s: the alert the card asks for is p95 > 10 s and
      a cold build has been measured at 30-40 s, so saturating at 30 s would hide exactly
      the spikes the dashboard exists to catch;
  (d) profile x model x surface combinations are capped and the tail folds, the same
      last-resort shape as the op cap;
  (e) a process with NO collector identity (a one-turn managed worker) keeps its legs in
      the pending bag instead of the registry, and the owner that receives them records
      them under ITS OWN labels — the worker's numbers, the owner's attribution;
  (f) a leg measurement never changes what the measured step returns, and never raises
      out of the turn it measures.
"""

import pytest

import perf_metrics
import turn_legs


@pytest.fixture(autouse=True)
def _clean_registry():
    perf_metrics.reset()
    turn_legs.reset()
    yield
    perf_metrics.reset()
    turn_legs.reset()


def _series(family="hermes_perf_turn_leg_seconds", suffix="_count"):
    """Every rendered ``family_suffix{labels}`` line, as (label-dict, value)."""
    out = []
    for line in perf_metrics.render().splitlines():
        if line.startswith(f"{family}{suffix}{{"):
            head, _, value = line.rpartition("} ")
            labels = dict(pair.split("=", 1) for pair in head[len(f"{family}{suffix}{{"):].split(","))
            out.append(({k: v.strip('"') for k, v in labels.items()}, value))
    return out


def _one(**want):
    """The single series whose labels contain ``want`` (asserts it exists and is unique)."""
    hits = [item for item in _series() if all(item[0].get(k) == v for k, v in want.items())]
    assert len(hits) == 1, f"expected exactly one series matching {want}, got {_series()}"
    return hits[0]


# ── (a) labels and one observation per leg ───────────────────────────────────


def test_a_leg_lands_on_the_leg_histogram_with_the_bounded_label_set():
    turn_legs.bind_turn(surface="tui_gateway", model="claude-opus-4-1", profile="evan")
    turn_legs.observe("memory_recall", 2.2)

    labels, count = _one(leg="memory_recall")
    assert labels == {"leg": "memory_recall", "profile": "evan", "model": "claude-opus-4-1",
                      "surface": "tui_gateway", "proc": "none"}
    assert count == "1"


def test_the_label_set_carries_no_session_or_connection_dimension():
    turn_legs.bind_turn(surface="matrix", model="m", profile="p")
    for leg in turn_legs.LEGS:
        turn_legs.observe(leg, 0.5)
    for labels, _ in _series():
        assert set(labels) == {"leg", "profile", "model", "surface", "proc"}


def test_the_leg_context_manager_times_the_block_it_wraps():
    turn_legs.bind_turn(surface="cli", model="m", profile="p")
    with turn_legs.leg("context_build"):
        pass
    _, count = _one(leg="context_build")
    assert count == "1"


def test_legged_decorator_preserves_the_wrapped_call_and_its_arguments():
    @turn_legs.legged("provider_select")
    def resolve(a, *, b=0):
        return a + b

    turn_legs.bind_turn(surface="cli", model="m", profile="p")
    assert resolve(2, b=3) == 5
    _one(leg="provider_select")


# ── (b) closed leg vocabulary ────────────────────────────────────────────────


def test_an_unknown_leg_name_folds_to_other_instead_of_minting_a_series():
    turn_legs.bind_turn(surface="cli", model="m", profile="p")
    turn_legs.observe("tyoped_leg_name", 1.0)

    assert set(turn_legs.LEGS) <= {"worker_spawn", "imports", "plugin_load", "tool_registry",
                                   "memory_recall", "context_build", "provider_select",
                                   "first_token_wait", "mcp_discovery", "other"}
    _one(leg="other")


# ── (c) the ladder must not saturate where the alert lives ───────────────────


def test_the_ladder_reaches_past_the_slowest_leg_a_turn_has_ever_shown():
    assert max(perf_metrics.BUCKETS_TURN_LEG_S) >= 300
    assert any(5 <= b <= 10 for b in perf_metrics.BUCKETS_TURN_LEG_S), \
        "the alert threshold (p95 > 10 s) must sit on a real bucket boundary"

    turn_legs.bind_turn(surface="cli", model="m", profile="p")
    turn_legs.observe("worker_spawn", 45.0)  # longer than the ADR-293 request ladder's ceiling
    lines = [ln for ln in perf_metrics.render().splitlines()
             if ln.startswith("hermes_perf_turn_leg_seconds_bucket") and 'leg="worker_spawn"' in ln]
    assert any('le="+Inf"' in ln and ln.endswith(" 1") for ln in lines)


# ── (d) cardinality cap on the label combinations ────────────────────────────


def test_label_combinations_beyond_the_cap_fold_and_the_cap_is_visible(monkeypatch):
    monkeypatch.setattr(perf_metrics, "_LEG_COMBO_CAP", 4)
    for i in range(25):
        turn_legs.bind_turn(surface=f"s{i}", model=f"m{i}", profile=f"p{i}")
        turn_legs.observe("context_build", 1.0)

    profiles = {labels["profile"] for labels, _ in _series()}
    assert len(profiles) <= perf_metrics._LEG_COMBO_CAP + 1, profiles
    assert any("other" in {labels[k] for k in ("profile", "model", "surface")} for labels, _ in _series())
    total = sum(int(value) for _, value in _series())
    assert total == 25, "folding merges series, it never drops observations"


# ── (e) the managed worker has no collector identity: ship, then ingest ───────


def test_every_leg_is_also_kept_in_a_per_turn_bag_because_a_worker_cannot_write_the_collector():
    # The one-turn managed worker is NOT one of the two monitored daemons (perf_metrics.
    # process_identity -> None, the t_e6042319 single-writer rule), so its own registry never
    # reaches a scraped file. Its numbers only reach Prometheus if they ride the owner wire.
    turn_legs.bind_turn(surface="tui_gateway", model="m", profile="p")
    with turn_legs.leg("imports"):
        pass
    turn_legs.observe("memory_recall", 2.0)

    assert set(turn_legs.pending()) == {"imports", "memory_recall"}
    assert turn_legs.pending()["memory_recall"] == pytest.approx(2.0)


def test_draining_the_bag_is_the_only_clearing_point_so_a_leg_is_never_shipped_twice():
    turn_legs.observe("imports", 1.0)
    assert turn_legs.drain() == {"imports": 1.0}
    assert turn_legs.drain() == {}

    turn_legs.observe("imports", 2.0)
    turn_legs.bind_turn(surface="cli", model="m", profile="p")  # a second bind restamps, keeps
    assert turn_legs.pending() == {"imports": 2.0}
    assert turn_legs.current_labels() == ("p", "m", "cli")


def test_the_owner_records_shipped_legs_once_under_its_own_labels():
    turn_legs.ingest({"imports": 3.5, "memory_recall": 2.0},
                     surface="tui_gateway", model="claude-opus-4-1", profile="evan")

    assert _one(leg="imports", proc="none")[1] == "1"
    assert _one(leg="memory_recall", proc="none")[1] == "1"
    sums = (float(ln.rsplit(" ", 1)[1]) for ln in perf_metrics.render().splitlines()
            if ln.startswith("hermes_perf_turn_leg_seconds_sum") and 'leg="imports"' in ln)
    assert next(sums) == pytest.approx(3.5)


def test_ingest_tolerates_a_frame_from_an_older_worker():
    for junk in (None, "legs", 7, [1, 2], {"imports": "fast"}, {"imports": None}):
        turn_legs.ingest(junk, surface="cli", model="m", profile="p")  # must not raise
    assert _series() == [], "a malformed frame records nothing"

    # A name this owner does not know (a newer worker) folds, exactly as observe() folds.
    turn_legs.ingest({"leg_the_owner_has_never_seen": 1.0}, surface="cli", model="m", profile="p")
    _one(leg="other")


# ── (f) accounting must never break the turn it measures ─────────────────────


def test_observing_garbage_bumps_the_failure_counter_rather_than_raising():
    turn_legs.bind_turn(surface="cli", model="m", profile="p")
    for bad in (None, "abc", float("nan"), float("inf"), -1.0, {}):
        turn_legs.observe("memory_recall", bad)  # must not raise
    assert "hermes_perf_metrics_failures_total" in perf_metrics.render()
    assert perf_metrics.render().count("hermes_perf_turn_leg_seconds_count") == 0


def test_unbound_labels_record_under_an_explicit_unknown_rather_than_the_launch_profile():
    turn_legs.observe("tool_registry", 1.0)
    labels, _ = _one(leg="tool_registry")
    assert labels["profile"] == turn_legs.UNBOUND and labels["surface"] == turn_legs.UNBOUND
