"""CPU load sampling and classification (t_bf3a5f0f voice-gap convoy).

Thresholds bracket the measured incident: the hermes VM showed load1
38 -> 57 -> 82 on 28 cores (ratio 1.36 -> 2.93) while the voice path died,
and the chronic baseline sits near 0.3. The guard must trip inside the
incident envelope and must never trip on the baseline.

Threshold-dependent assertions run under ``patch.dict`` (cleared env) rather
than fixture ordering: the root conftest pins both knobs to 99 for suite
determinism, and this file tests those very knobs.
"""

import os
import pathlib
from unittest import mock

import pytest

from gateway.cpu_status import (
    DEFAULT_CRITICAL_RATIO,
    DEFAULT_ELEVATED_RATIO,
    PRESSURE_LEVELS,
    classify_load,
    sample_load,
)


def _ratio(ratio: float, cores: int = 28) -> dict:
    """A synthetic sample at a given load1-per-core ratio (28c default: the
    hermes VM's core count from the incident)."""
    return {"load1": ratio * cores, "cores": cores}


def _env(sample: dict, **knobs: str) -> str:
    """Classify *sample* with a cleared env plus explicit knob values."""
    with mock.patch.dict(os.environ, knobs, clear=True):
        return classify_load(sample)


class TestClassifyRatios:
    def test_chronic_baseline_is_ok(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            assert classify_load(_ratio(0.3)) == "ok"

    def test_elevated_at_the_floor_and_between_floors(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            assert classify_load(_ratio(DEFAULT_ELEVATED_RATIO)) == "elevated"
            assert classify_load(_ratio(1.5)) == "elevated"

    def test_critical_at_the_floor(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            assert classify_load(_ratio(DEFAULT_CRITICAL_RATIO)) == "critical"

    def test_incident_peak_is_critical(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            assert classify_load(_ratio(2.93)) == "critical"  # load1 82 / 28c

    def test_just_below_the_elevated_floor_is_ok(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            assert classify_load({"load1": 34.99, "cores": 28}) == "ok"

    def test_small_box_trips_on_ratio_not_absolute_load(self):
        # load1 3 on 2 cores is saturation (1.5x); it must not need load1 56.
        with mock.patch.dict(os.environ, {}, clear=True):
            assert classify_load({"load1": 3.0, "cores": 2}) == "elevated"


class TestFailOpen:
    @pytest.mark.parametrize("sample", [
        {},
        {"load1": 10.0},
        {"cores": 28},
        {"load1": -1.0, "cores": 28},
        {"load1": 10.0, "cores": 0},
        {"load1": "loud", "cores": 28},
        {"load1": float("inf"), "cores": 28},
        {"load1": float("nan"), "cores": 28},
    ], ids=["empty", "no-cores", "no-load", "negative", "zero-cores", "string", "inf", "nan"])
    def test_malformed_sample_is_unknown_never_ok(self, sample):
        assert classify_load(sample) == "unknown"

    def test_non_mapping_is_unknown(self):
        from typing import Any, cast
        junk = cast(Any, [1.0, 28.0])  # deliberately wrong type: a read glitch must not gate
        assert classify_load(junk) == "unknown"

    def test_levels_are_exhaustive(self):
        assert set(PRESSURE_LEVELS) == {"ok", "elevated", "critical", "unknown"}


class TestOpsKnobs:
    def test_threshold_99_disables_the_guard(self):
        # The documented rollback knob: incident-peak load passes as ok.
        assert _env(
            _ratio(2.93),
            HERMES_CPU_GUARD_ELEVATED="99",
            HERMES_CPU_GUARD_CRITICAL="99",
        ) == "ok"

    def test_lowered_elevated_floor_trips_earlier(self):
        assert _env(_ratio(0.6), HERMES_CPU_GUARD_ELEVATED="0.5") == "elevated"

    def test_garbage_or_nonpositive_env_falls_back_to_defaults(self):
        with mock.patch.dict(os.environ,
                             {"HERMES_CPU_GUARD_ELEVATED": "loud-no",
                              "HERMES_CPU_GUARD_CRITICAL": "-3"}, clear=True):
            assert classify_load(_ratio(1.5)) == "elevated"  # default 1.25 in force
            assert classify_load(_ratio(2.1)) == "critical"  # default 2.0 in force

    def test_env_is_read_per_call(self):
        sample = _ratio(1.5)
        with mock.patch.dict(os.environ, {}, clear=True):
            assert classify_load(sample) == "elevated"
        with mock.patch.dict(os.environ,
                             {"HERMES_CPU_GUARD_ELEVATED": "99",
                              "HERMES_CPU_GUARD_CRITICAL": "99"}, clear=True):
            assert classify_load(sample) == "ok"  # no restart needed


class TestSampleLoad:
    def test_live_sample_is_sane_or_empty(self):
        sample = sample_load()
        if sample:  # Linux with a readable /proc
            assert sample["load1"] >= 0.0
            assert sample["cores"] >= 1.0
            assert classify_load(sample) in PRESSURE_LEVELS

    def test_unreadable_proc_is_empty(self, monkeypatch):
        def boom(self, *args, **kwargs):
            raise OSError("no /proc here")

        monkeypatch.setattr(pathlib.Path, "read_text", boom)
        assert sample_load() == {}

    def test_garbage_content_is_empty(self, monkeypatch):
        monkeypatch.setattr(
            pathlib.Path, "read_text", lambda self, *a, **k: "not a loadavg")
        assert sample_load() == {}

    def test_missing_cpu_count_is_empty(self, monkeypatch):
        monkeypatch.setattr(
            pathlib.Path, "read_text",
            lambda self, *a, **k: "0.42 0.40 0.40 1/123 4567\n")
        monkeypatch.setattr("os.cpu_count", lambda: None)
        assert sample_load() == {}
