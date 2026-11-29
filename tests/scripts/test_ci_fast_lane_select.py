"""The fast-lane selector: deterministic, budgeted, and immune to duration-file poison.

tests that run pytest inside pytest (the runner's own meta tests) write
their temp-dir paths into test_durations.json; the selector must never
promote such an entry — or an absolute path, or a drive-letter path — into
the committed lane manifest.
"""
from scripts.ci import fast_lane_select as sel


def test_meta_test_temp_paths_never_enter_the_lane():
    durations = {
        "tests/a_fast_test.py": 1.0,
        "/var/tmp/hermes-pytest-0/r-abc/pytest-0/test_x0/probe.py": 1.0,
        "C:\\Users\\runner\\AppData\\probe.py": 1.0,
        "scripts/not_a_test.py": 1.0,
        "tests/b_fast_test.py": 2.0,
    }
    lane = sel.select(durations, budget_s=100.0, max_file_s=10.0)
    assert set(lane) == {"tests/a_fast_test.py", "tests/b_fast_test.py"}


def test_selection_is_a_deterministic_prefix_under_budget():
    durations = {f"tests/t{i:02d}_test.py": float(i) for i in range(1, 11)}
    lane = sel.select(durations, budget_s=6.0, max_file_s=10.0)
    assert set(lane) == {"tests/t01_test.py", "tests/t02_test.py", "tests/t03_test.py"}
    # A file that does not fit is skipped, not forced: t04 busts the budget,
    # and selection takes the affordable tail rather than stopping.
    lane_gappy = sel.select({**durations, "tests/t01_test.py": 0.5}, budget_s=4.0, max_file_s=10.0)
    assert sum(lane_gappy.values()) <= 4.0
    assert "tests/t02_test.py" in lane_gappy


def test_slow_files_are_not_lane_material_even_with_budget():
    durations = {"tests/slowpoke_test.py": 60.0, "tests/quick_test.py": 1.0}
    lane = sel.select(durations, budget_s=500.0, max_file_s=10.0)
    assert set(lane) == {"tests/quick_test.py"}


def test_worst_observed_duration_wins_across_rounds(tmp_path, capsys):
    warm = tmp_path / "warm.json"
    cold = tmp_path / "cold.json"
    warm.write_text('{"tests/a_test.py": 1.0}', encoding="utf-8")
    cold.write_text('{"tests/a_test.py": 2.5}', encoding="utf-8")
    # A cold-clone measurement of 2.5 must not be laundered to 1.0 by merge
    # order: the file does not fit a 2.2 budget whichever file is read first.
    assert sel.main(["--budget-s", "2.2", str(warm), str(cold)]) == 0
    first = capsys.readouterr().out
    assert sel.main(["--budget-s", "2.2", str(cold), str(warm)]) == 0
    second = capsys.readouterr().out
    assert first.startswith("0 files")
    assert second == first
