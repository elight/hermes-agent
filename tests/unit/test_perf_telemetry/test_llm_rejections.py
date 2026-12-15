"""hermes_perf_llm_rejections_total — rejected model calls per provider path (t_2accb7a2).

The 2026-12-12 reasoning-effort 400 storm was invisible on the hermes-agent perf dash:
nothing counted provider 4xx. One counter per (provider/model) turns the next storm into a
spike. Cardinality follows the ADR-293 law: labels inside the existing budget, the op-cap
fold, and the family only ever counts rejections."""
import perf_metrics


def _setup():
    perf_metrics.reset()


def _teardown():
    perf_metrics.reset()


def test_rejections_render_one_series_per_provider_path():
    _setup()
    try:
        perf_metrics.note_llm_rejection(provider="custom:gozer", model="flashnext", status=400)
        perf_metrics.note_llm_rejection(provider="custom:gozer", model="flashnext", status=400)
        perf_metrics.note_llm_rejection(provider="gpud", model="qwen4-35b-a3b", status=404)
        out = perf_metrics.render()
        assert ('hermes_perf_llm_rejections_total{proto="http",surface="provider",'
                'op="custom:gozer/flashnext",status_class="error",proc="none"} 2') in out
        assert ('hermes_perf_llm_rejections_total{proto="http",surface="provider",'
                'op="gpud/qwen4-35b-a3b",status_class="error",proc="none"} 1') in out
    finally:
        _teardown()


def test_storm_of_one_shape_stays_one_series():
    """1000 rejected requests of one shape must be ONE series with value 1000 — the storm is
    a spike in a line, not a label explosion."""
    _setup()
    try:
        for _ in range(1000):
            perf_metrics.note_llm_rejection(provider="custom:gozer", model="flashnext", status=400)
        out = perf_metrics.render()
        lines = [ln for ln in out.splitlines()
                 if ln.startswith("hermes_perf_llm_rejections_total{")]
        assert len(lines) == 1, out
        assert lines[0].endswith(" 1000")
    finally:
        _teardown()


def test_never_raises_on_garbage():
    """The boundary is the contract: whatever the caller carries, accounting never raises."""
    from typing import Any
    _setup()
    try:
        bad_cases: list[dict[str, Any]] = [
            {"provider": None, "model": None, "status": None},
            {"provider": 123, "model": object(), "status": "x"},
        ]
        for bad in bad_cases:
            perf_metrics.note_llm_rejection(**bad)  # must not raise
        assert perf_metrics._FAILED >= 0
    finally:
        _teardown()
