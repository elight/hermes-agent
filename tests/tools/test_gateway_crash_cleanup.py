"""Behavioural tests for the gateway-crash cleanup tool.

Incident reference: ``hermes-gateway.service`` was SIGKILLed with a large
blast of absorbed children (systemd logged ~60 ``Killing process ... with
signal SIGKILL`` lines); the fixtures under
``tests/fixtures/gateway_crash_cleanup/`` are a trimmed, de-identified copy
of the real ``journalctl --user -u hermes-gateway`` crash window plus
synthetic graceful/OOM/no-death counterparts.

Everything is hermetic: external observation goes through an injected fake
``run`` callable, YAML validation through a fake parser, pid liveness through
a fake predicate, and every filesystem touch lands in ``tmp_path``. No test
touches systemd, the journal, the webhook listener, or ``~/.hermes/``.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MODULE_PATH = _REPO_ROOT / "tools" / "one_shot" / "gateway_crash_cleanup.py"
_FIXTURES = _REPO_ROOT / "tests" / "fixtures" / "gateway_crash_cleanup"

_spec = importlib.util.spec_from_file_location("gateway_crash_cleanup", _MODULE_PATH)
assert _spec is not None and _spec.loader is not None
gcc = importlib.util.module_from_spec(_spec)
# Register before exec: PEP 563 deferred annotations in the dataclasses below
# resolve through sys.modules[__name__].
sys.modules.setdefault("gateway_crash_cleanup", gcc)
_spec.loader.exec_module(gcc)

NOW = datetime(2026, 12, 1, 5, 45, 0, tzinfo=UTC)
DEATH = datetime(2026, 12, 1, 5, 33, 58, tzinfo=UTC)
RESTART = datetime(2026, 12, 1, 5, 34, 15, tzinfo=UTC)
EST = timezone(timedelta(hours=-5))
DEATH_LOCAL = datetime(2026, 12, 1, 5, 33, 58, tzinfo=EST)
RESTART_LOCAL = datetime(2026, 12, 1, 5, 34, 15, tzinfo=EST)


class FakeRun:
    """Injected replacement for subprocess.run keyed on substring of the argv."""

    def __init__(self, replies=None, default=("", 0)):
        self.calls = []
        self.replies = replies or {}
        self.default = default

    def __call__(self, argv, timeout=30):
        joined = " ".join(str(part) for part in argv)
        self.calls.append([str(part) for part in argv])
        for needle, (stdout, returncode) in self.replies.items():
            if needle in joined:
                return subprocess.CompletedProcess(argv, returncode, stdout, "")
        return subprocess.CompletedProcess(argv, self.default[1], self.default[0], "")


def _events(name: str):
    entries = json.loads((_FIXTURES / name).read_text())
    return [(gcc.parse_realtime_ts(entry), gcc.message_text(entry)) for entry in entries]


def _gateway(start_ts=RESTART, pid=3748900, n_restarts=12):
    return {"start_ts": start_ts, "start_raw": start_ts.strftime("%a %Y-%m-%d %H:%M:%S UTC"),
            "pid": pid, "n_restarts": n_restarts, "active": "active"}


def _ctx(tmp_path, mode="dry-run", start_ts=RESTART, **overrides):
    fields = dict(mode=mode, only=frozenset(), run=FakeRun(), home=tmp_path / ".hermes",
                  now=NOW, gateway=_gateway(start_ts=start_ts), death_ts=DEATH,
                  incident={"class": "hard", "key": "3748900:x", "blast": 60},
                  yaml_parses=lambda text: True, pid_alive=lambda pid: True,
                  health_fetch=lambda url: {"status": "ok"})
    fields.update(overrides)
    return gcc.Context(**fields)


@pytest.fixture(autouse=True)
def _hermetic_dispatch_env(monkeypatch):
    """Scrub dispatcher/task-terminal env so tests see an operator shell.

    Workers run with HERMES_KANBAN_DB/HERMES_KANBAN_TASK/
    HERMES_DELEGATED_CHILD_CONTEXT and HERMES_TIMEZONE/HERMES_HOME set (the
    round-2 reviewer box does too). C4's fence check and C10's effective-zone
    chain read os.environ, so without this the suite's outcome would depend on
    where pytest is invoked. Tests opt back in with monkeypatch.setenv.
    """
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_TASK", "HERMES_DELEGATED_CHILD_CONTEXT",
                "HERMES_TIMEZONE", "HERMES_HOME"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def local_zone_utc(monkeypatch):
    """Pin 'server local' to UTC so zone-fallback tests are box-independent.

    ``datetime.now().astimezone().tzinfo`` reads the C timezone; TZ+tzset
    pins it, and teardown re-tzsets after monkeypatch restores the env.
    """
    monkeypatch.setenv("TZ", "UTC")
    if hasattr(time, "tzset"):
        time.tzset()
    yield
    monkeypatch.undo()
    if hasattr(time, "tzset"):
        time.tzset()


def _systemctl_stdout(start_ts=RESTART, pid=3748900):
    # Key=Value lines, deliberately in the order systemd really echoed them on
    # the live box (NRestarts first, despite query order): parsing must be by
    # property name, never by position.
    return (f"NRestarts=12\n"
            f"ExecMainStartTimestamp={start_ts.strftime('%a %Y-%m-%d %H:%M:%S UTC')}\n"
            f"ExecMainPID={pid}\n"
            f"ActiveState=active\n")


def _journal_stdout(name: str):
    entries = json.loads((_FIXTURES / name).read_text())
    return "".join(json.dumps(entry) + "\n" for entry in entries)


# -- C1 classification --------------------------------------------------------


class TestClassifier:
    def test_real_hard_capture_classifies_hard_with_blast_count(self):
        events = _events("journal_hard.json")
        kill_lines = sum(1 for _, message in events if "Killing process" in message)
        assert kill_lines >= 10  # fixture preserves the real blast ordering
        death_class, blast, death_ts = gcc.classify_journal_events(events)
        assert death_class is gcc.DeathClass.HARD
        assert blast == kill_lines  # every SIGKILL line follows the fatal exit marker
        assert death_ts is not None and death_ts < RESTART

    def test_graceful_stop_and_restart_is_not_an_incident(self):
        death_class, blast, death_ts = gcc.classify_journal_events(_events("journal_graceful.json"))
        assert death_class is gcc.DeathClass.GRACEFUL
        assert (blast, death_ts) == (0, None)

    def test_oom_result_outranks_hard_markers(self):
        # Same 'status=9/KILL' text as a hard kill; the oom-kill result reclassifies.
        death_class, _blast, _ts = gcc.classify_journal_events(_events("journal_oom.json"))
        assert death_class is gcc.DeathClass.OOM

    def test_healthy_journal_is_nothing(self):
        death_class, _blast, _ts = gcc.classify_journal_events(_events("journal_none.json"))
        assert death_class is gcc.DeathClass.NOTHING

    def test_hard_wins_over_graceful_markers_in_same_window(self):
        events = [
            (None, "hermes-gateway.service: Scheduled restart job, restart counter is at 3."),
            (None, "hermes-gateway.service: Main process exited, code=killed, status=9/KILL"),
            (None, "hermes-gateway.service: Killing process 4242 (python3) with signal SIGKILL."),
        ]
        death_class, blast, _ts = gcc.classify_journal_events(events)
        assert (death_class, blast) == (gcc.DeathClass.HARD, 1)

    def test_abort_and_dump_variants_count_as_hard(self):
        for marker in ("Main process exited, code=killed, status=6/ABRT",
                       "Main process exited, code=dumped, status=11/SEGV"):
            death_class, _blast, _ts = gcc.classify_journal_events([(None, marker)])
            assert death_class is gcc.DeathClass.HARD, marker

    def test_later_hard_kill_wins_over_earlier_oom(self):
        # Regression: the incident box logged an oom-kill AND a manual SIGKILL
        # within one lookback window. The LAST death marker classifies; an
        # earlier OOM must not swallow the newer hard kill (both present 2026-12-01).
        events = [
            (None, "hermes-gateway.service: Main process exited, code=killed, status=9/KILL"),
            (None, "hermes-gateway.service: Failed with result 'oom-kill'."),
            (None, "hermes-gateway.service: Main process exited, code=killed, status=9/KILL"),
            (None, "hermes-gateway.service: Killing process 3748923 (sh) with signal SIGKILL."),
        ]
        death_class, blast, _ts = gcc.classify_journal_events(events)
        assert (death_class, blast) == (gcc.DeathClass.HARD, 1)


# -- systemctl state parsing ------------------------------------------------------


class TestGatewayState:
    def test_properties_bind_by_name_not_position(self):
        # systemd echoed NRestarts FIRST on the live box even though the query
        # asked for ExecMainStartTimestamp first; positional parsing misbound
        # the restart counter as the start timestamp and the tool went blind.
        seen: list[list[str]] = []

        def fake_run(argv, timeout=30):
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, _systemctl_stdout(), "")

        state = gcc.query_gateway_state(fake_run, "hermes-gateway")
        assert state["start_ts"] == RESTART
        assert state["pid"] == 3748900
        assert state["n_restarts"] == 12
        assert state["active"] == "active"
        assert "--value" not in seen[0]

    def test_empty_output_is_unavailable_not_silently_blind(self):
        with pytest.raises(gcc.SystemdUnavailable):
            gcc.query_gateway_state(lambda argv, timeout=30: subprocess.CompletedProcess(argv, 0, "", ""),
                                    "hermes-gateway")


# -- C5 broken-config repair ----------------------------------------------------


# Fake YAML validator: the real defect ('{}' line then mappings) and anything
# with an unclosed flow '[' are 'unparseable'; everything else parses.
def _fake_yaml(text: str):
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.splitlines()[0] == "{}":
        return False
    return "[" not in text


class TestCurlyRepair:
    def test_strips_the_exact_empty_mapping_prefix(self):
        text = "{}\nmodel:\n  default: flashnext\n"
        assert gcc.repair_curly_prefix(text, lambda body: body.startswith("model")) == \
            "model:\n  default: flashnext\n"

    def test_leaves_other_defects_to_a_card(self):
        assert gcc.repair_curly_prefix("model: [broken\n", lambda body: True) is None
        # remainder still broken -> refuse
        assert gcc.repair_curly_prefix("{}\nmodel: [\n", lambda body: "[" not in body) is None
        # nothing after the prefix -> refuse
        assert gcc.repair_curly_prefix("{}\n", lambda body: True) is None

    def test_c5_run_repairs_curly_defect_and_reports_the_rest(self, tmp_path):
        home = tmp_path / ".hermes"
        (home / "profiles" / "pecm").mkdir(parents=True)
        (home / "profiles" / "broken").mkdir(parents=True)
        (home / "profiles" / "good").mkdir(parents=True)
        broken_yaml = home / "profiles" / "pecm" / "config.yaml"
        broken_yaml.write_text("{}\nmodel:\n  default: flashnext\n")
        hopeless_yaml = home / "profiles" / "broken" / "config.yaml"
        hopeless_yaml.write_text("model: [\n")
        good_yaml = home / "profiles" / "good" / "config.yaml"
        good_yaml.write_text("model:\n  default: ok\n")
        ctx = _ctx(tmp_path, mode="run", yaml_parses=_fake_yaml, home=home)
        result = gcc.check_c5_profile_configs(ctx)
        assert result.status == "FIXED"
        assert broken_yaml.read_text() == "model:\n  default: flashnext\n"
        assert hopeless_yaml.read_text() == "model: [\n"  # untouched — card, not repair
        assert good_yaml.read_text() == "model:\n  default: ok\n"
        assert "broken" in result.detail and "pecm" in result.detail

    def test_c5_dry_run_previews_without_touching(self, tmp_path):
        home = tmp_path / ".hermes"
        (home / "profiles" / "pecm").mkdir(parents=True)
        broken_yaml = home / "profiles" / "pecm" / "config.yaml"
        broken_yaml.write_text("{}\nmodel:\n  default: flashnext\n")
        ctx = _ctx(tmp_path, mode="dry-run", yaml_parses=_fake_yaml, home=home)
        result = gcc.check_c5_profile_configs(ctx)
        assert result.status == "REPORT"
        assert "dry-run" in result.detail
        assert broken_yaml.read_text() == "{}\nmodel:\n  default: flashnext\n"

    def test_c5_skips_without_a_yaml_parser(self, tmp_path):
        ctx = _ctx(tmp_path, yaml_parses=lambda text: None)
        assert gcc.check_c5_profile_configs(ctx).status == "SKIP"


# -- YAML seam: the oracle must be the config's CONSUMER (round-1 finding) --------


class TestYamlSeam:
    def test_seam_validates_with_the_consumer_never_pyyaml(self, monkeypatch):
        # Round-1 differential: PyYAML validates a duplicate-key document the
        # consumer (hermes_yaml, DuplicateKeyError) rejects — a PyYAML-oracled
        # '{}}' repair reports FIXED on bytes Hermes still cannot read.
        seen: list[str] = []

        class FakeHermesYaml:
            @staticmethod
            def safe_load(text):
                seen.append("hermes_yaml")
                raise ValueError("consumer rejects duplicate keys")

        class FakePyYaml:
            @staticmethod
            def safe_load(text):
                seen.append("yaml")

        monkeypatch.setitem(sys.modules, "hermes_yaml", FakeHermesYaml)
        monkeypatch.setitem(sys.modules, "yaml", FakePyYaml)
        assert gcc.yaml_parses_or_none("x: 1\nx: 2\n") is False
        assert seen == ["hermes_yaml"]

    def test_seam_skips_when_consumer_unreachable_even_if_pyyaml_present(self, monkeypatch):
        class FakePyYaml:
            @staticmethod
            def safe_load(text):
                pass  # PyYAML would happily accept the duplicate-key doc

        monkeypatch.setitem(sys.modules, "hermes_yaml", None)  # import -> ImportError
        monkeypatch.setitem(sys.modules, "yaml", FakePyYaml)
        # No weaker-oracle fallback: None (SKIP), never True.
        assert gcc.yaml_parses_or_none("x: 1\nx: 2\n") is None

    def test_real_consumer_rejects_duplicate_keys(self):
        if gcc.yaml_parses_or_none("x: 1") is None:
            pytest.skip("hermes_yaml seam unreachable on this interpreter")
        assert gcc.yaml_parses_or_none("x: 1\n") is True
        assert gcc.yaml_parses_or_none("x: 1\nx: 2\n") is False


class TestC5ConsumerOracle:
    """Round-1 finding via the DEFAULT seam (the real hermes_yaml when this
    interpreter can import it; skipped otherwise): a '{}}' file whose remainder
    the consumer rejects must be REPORTed, never written."""

    def _home_cfg(self, tmp_path, body):
        home = tmp_path / ".hermes"
        (home / "profiles" / "pecm").mkdir(parents=True)
        cfg = home / "profiles" / "pecm" / "config.yaml"
        cfg.write_text(body)
        return home, cfg

    def test_duplicate_key_remainder_is_reported_never_written(self, tmp_path):
        if gcc.yaml_parses_or_none("x: 1") is None:
            pytest.skip("hermes_yaml seam unreachable on this interpreter")
        body = "{}\nx: 1\nx: 2\n"  # reviewer harness 'duplicate-key' shape (FALSE_REPAIR=1)
        home, cfg = self._home_cfg(tmp_path, body)
        ctx = _ctx(tmp_path, mode="run", home=home, yaml_parses=gcc.yaml_parses_or_none)
        result = gcc.check_c5_profile_configs(ctx)
        assert result.status == "REPORT"
        assert cfg.read_text() == body  # untouched — no silent corruption

    def test_clean_curly_defect_repairs_under_the_real_consumer(self, tmp_path):
        if gcc.yaml_parses_or_none("x: 1") is None:
            pytest.skip("hermes_yaml seam unreachable on this interpreter")
        home, cfg = self._home_cfg(tmp_path, "{}\nmodel:\n  default: flashnext\n")
        ctx = _ctx(tmp_path, mode="run", home=home, yaml_parses=gcc.yaml_parses_or_none)
        result = gcc.check_c5_profile_configs(ctx)
        assert result.status == "FIXED"
        assert cfg.read_text() == "model:\n  default: flashnext\n"


# -- C4 stale kanban claims -----------------------------------------------------


def _make_board(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("create table task_runs (task_id text, worker_pid integer, status text)")
    con.executemany("insert into task_runs values (?, ?, ?)", rows)
    con.commit()
    con.close()


class TestStaleClaims:
    def test_selection_keeps_only_dead_worker_pids(self):
        rows = [("t1", 999999), ("t2", 4242), ("t3", None)]
        assert gcc.select_stuck_task_runs(rows, lambda pid: pid == 4242) == [("t1", 999999)]

    def _home_with_boards(self, tmp_path):
        home = tmp_path / ".hermes"
        _make_board(home / "kanban.db", [("t1", 999999, "running"), ("t2", 4242, "running"),
                                         ("t3", None, "done")])
        _make_board(home / "kanban" / "boards" / "b1" / "kanban.db", [("t4", 999998, "running")])
        return home

    def test_dry_run_previews_reclaims_without_running_anything(self, tmp_path):
        home = self._home_with_boards(tmp_path)
        run = FakeRun()
        ctx = _ctx(tmp_path, mode="dry-run", home=home, run=run, pid_alive=lambda pid: pid == 4242)
        result = gcc.check_c4_stale_claims(ctx)
        assert result.status == "SKIP"
        assert "t1" in result.detail and "t4" in result.detail
        assert run.calls == []

    def test_run_reclaims_each_stale_claim_with_an_explicit_board(self, tmp_path):
        home = self._home_with_boards(tmp_path)
        run = FakeRun()
        ctx = _ctx(tmp_path, mode="run", home=home, run=run, pid_alive=lambda pid: pid == 4242)
        result = gcc.check_c4_stale_claims(ctx)
        assert result.status == "FIXED"
        reclaimed = [call for call in run.calls if "reclaim" in call]
        assert len(reclaimed) == 2
        # Round-1 finding: a reclaim argv without --board resolves through
        # get_current_board(), silently targeting whatever board is CURRENT —
        # not the DB the row was scanned from. Every reclaim must name the
        # slug that resolves to its own file (shared kanban.db == 'default',
        # per kanban_db.kanban_db_path).
        for call in reclaimed:
            assert "--board" in call
        default_call = next(call for call in reclaimed if "t1" in call)
        assert default_call[default_call.index("--board") + 1] == "default"
        assert "--reason" in default_call
        board_call = next(call for call in reclaimed if "t4" in call)
        assert board_call[board_call.index("--board") + 1] == "b1"

    def test_db_without_a_board_slug_is_held_never_misreclaimed(self, tmp_path):
        # '--board default' resolves to <root>/kanban.db, so it does NOT
        # address the legacy boards/default/kanban.db husk. A row that no slug
        # resolves to must be held (REPORT), never reclaimed via the current
        # board.
        home = tmp_path / ".hermes"
        _make_board(home / "kanban" / "boards" / "default" / "kanban.db",
                    [("t9", 999997, "running")])
        run = FakeRun()
        ctx = _ctx(tmp_path, mode="run", home=home, run=run, pid_alive=lambda pid: False)
        result = gcc.check_c4_stale_claims(ctx)
        assert result.status == "REPORT"
        assert all("reclaim" not in call for call in run.calls)
        assert "t9" in result.detail

    def test_healthy_board_passes(self, tmp_path):
        home = tmp_path / ".hermes"
        _make_board(home / "kanban.db", [("t2", 4242, "running")])
        ctx = _ctx(tmp_path, home=home, pid_alive=lambda pid: True)
        assert gcc.check_c4_stale_claims(ctx).status == "PASS"


# -- C4 board fence (round-2 finding B) -------------------------------------------


class TestC4BoardFence:
    """Inside the dispatcher fence, --board does NOT outrank the pin.

    kanban_db._board_path:553-556 (round-2 measurement): with
    HERMES_KANBAN_DB set, _explicit_board_intent_pinned() makes the pin win
    over an explicit --board, so a reclaim from any dispatched/delegated
    terminal hits the PINNED board (measured: --board catsdb resolved to
    island-of-misfit-cards). The tool must hold every reclaim and REPORT
    "run from an operator shell"; stripping the fence vars from the child
    env is forbidden — that is what protects dispatched workers.
    """

    def _home_with_stuck_row(self, tmp_path):
        home = tmp_path / ".hermes"
        _make_board(home / "kanban.db", [("t1", 999999, "running")])
        return home

    @pytest.mark.parametrize("var", ["HERMES_KANBAN_DB", "HERMES_KANBAN_TASK",
                                     "HERMES_DELEGATED_CHILD_CONTEXT"])
    def test_fence_env_holds_every_reclaim_and_reports(self, tmp_path, monkeypatch, var):
        home = self._home_with_stuck_row(tmp_path)
        monkeypatch.setenv(var, "/home/pinned/kanban.db")
        run = FakeRun()
        ctx = _ctx(tmp_path, mode="run", home=home, run=run, pid_alive=lambda pid: False)
        result = gcc.check_c4_stale_claims(ctx)
        assert result.status == "REPORT"
        assert not [call for call in run.calls if "reclaim" in call]
        assert var in result.detail and "operator shell" in result.detail

    def test_operator_shell_reclaims_after_fence_scrub(self, tmp_path):
        # The autouse fixture scrubbed every fence var: an operator shell must
        # still reclaim normally (the hold is conditional, not blanket).
        home = self._home_with_stuck_row(tmp_path)
        run = FakeRun()
        ctx = _ctx(tmp_path, mode="run", home=home, run=run, pid_alive=lambda pid: False)
        result = gcc.check_c4_stale_claims(ctx)
        assert result.status == "FIXED"
        assert [call for call in run.calls if "reclaim" in call]


# -- C10 missed cron during the outage -------------------------------------------


def _jobs(*jobs):
    return {"jobs": list(jobs)}


class TestDbIntegrity:
    def test_small_db_gets_full_quick_check_and_corruption_is_reported(self, tmp_path):
        home = tmp_path / ".hermes"
        home.mkdir()
        good = home / "kanban.db"
        _make_board(good, [("t1", 1, "done")])
        ctx = _ctx(tmp_path, home=home)
        assert gcc.check_c8_db_integrity(ctx).status == "PASS"
        good.write_bytes(good.read_bytes()[:64] + b"\xff" * 4096)
        assert gcc.check_c8_db_integrity(ctx).status == "REPORT"

    def test_oversized_db_is_readability_checked_not_full_scanned(self, tmp_path, monkeypatch):
        # A full quick_check on multi-GB live DBs storms the gateway with I/O;
        # above the cap the check must only verify open + schema readability.
        home = tmp_path / ".hermes"
        home.mkdir()
        big = home / "state.db"
        _make_board(big, [("t1", 1, "done")])
        monkeypatch.setattr(gcc, "C8_SIZE_LIMIT_BYTES", 16)  # any real db is 'huge'
        result = gcc.check_c8_db_integrity(_ctx(tmp_path, home=home))
        assert result.status == "PASS"
        assert "schema-only" in result.detail

    def test_header_garbage_is_reported_even_when_oversized(self, tmp_path, monkeypatch):
        home = tmp_path / ".hermes"
        home.mkdir()
        (home / "state.db").write_bytes(b"not a database" * 100)
        monkeypatch.setattr(gcc, "C8_SIZE_LIMIT_BYTES", 16)
        assert gcc.check_c8_db_integrity(_ctx(tmp_path, home=home)).status == "REPORT"


class TestMissedCron:
    def test_cron_interval_and_once_jobs_in_the_window_are_missed(self):
        payload = _jobs(
            {"id": "j_cron", "enabled": True, "schedule": {"kind": "cron", "expr": "* * * * *"}},
            {"id": "j_quiet", "enabled": True, "schedule": {"kind": "cron", "expr": "0 12 * * 5"}},
            {"id": "j_interval", "enabled": True, "last_run_at": "2026-12-01T04:34:00-05:00",
             "schedule": {"kind": "interval", "minutes": 60}},
            {"id": "j_late_interval", "enabled": True, "last_run_at": "2026-12-01T05:00:00-05:00",
             "schedule": {"kind": "interval", "minutes": 60}},
            {"id": "j_once", "enabled": True, "schedule": {"kind": "once", "run_at": "2026-12-01T05:34:00-05:00"}},
            {"id": "j_once_done", "enabled": True, "last_run_at": "2026-12-01T05:34:10-05:00",
             "schedule": {"kind": "once", "run_at": "2026-12-01T05:34:00-05:00"}},
            {"id": "j_off", "enabled": False, "schedule": {"kind": "cron", "expr": "* * * * *"}},
        )
        assert set(gcc.missed_cron_jobs(payload, DEATH_LOCAL, RESTART_LOCAL)) == \
            {"j_cron", "j_interval", "j_once"}

    def test_croniter_subset_handles_step_range_and_dow(self):
        monday_0500 = datetime(2026, 11, 30, 5, 0, tzinfo=UTC)
        monday_0502 = datetime(2026, 11, 30, 5, 2, tzinfo=UTC)
        assert gcc.cron_fires_in("0 5 * * 1", monday_0500, monday_0500)       # Monday
        assert not gcc.cron_fires_in("0 5 * * 2", monday_0500, monday_0502)
        assert gcc.cron_fires_in("*/1 * * * *", monday_0500, monday_0502)
        assert gcc.cron_fires_in("0 5 * * 7", datetime(2026, 11, 29, 5, 0, tzinfo=UTC),
                                 datetime(2026, 11, 29, 5, 0, tzinfo=UTC))  # Sunday as 7
        assert not gcc.cron_fires_in("bogus", monday_0500, monday_0502)


class TestMissedCronTimezones:
    # Round-1 finding: Hermes evaluates each cron job in the job's DECLARED
    # timezone (cron/jobs.py uses croniter in job['timezone']); the minute-walk
    # in UTC FALSE-PASSED 3 of 10 declared-tz jobs on the live box.

    def test_declared_timezone_job_is_assessed_in_local_wall_clock(self):
        # 2026-12-01 is EST (UTC-5): 09:00 local == 14:00 UTC.
        ny_job = {"id": "j_ny", "enabled": True, "timezone": "America/New_York",
                  "schedule": {"kind": "cron", "expr": "0 9 * * *"}}
        utc_job = {"id": "j_utc", "enabled": True, "timezone": "UTC",
                   "schedule": {"kind": "cron", "expr": "0 9 * * *"}}
        payload = _jobs(ny_job, utc_job)
        death = datetime(2026, 12, 1, 14, 0, tzinfo=UTC)
        restart = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
        assert gcc.missed_cron_jobs(payload, death, restart) == ["j_ny"]

    def test_unknown_timezone_falls_back_to_utc_and_is_never_dropped(self):
        job = {"id": "j_bad", "enabled": True, "timezone": "Mars/Olympus_Mons",
               "schedule": {"kind": "cron", "expr": "0 9 * * *"}}
        death = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
        restart = datetime(2026, 12, 1, 9, 5, tzinfo=UTC)
        assert gcc.missed_cron_jobs(_jobs(job), death, restart) == ["j_bad"]


class TestC10EffectiveZone:
    """Round-2 finding A: jobs WITHOUT a declared timezone run in the
    profile's zone, not UTC. Hermes: cron/jobs.py:1243
    `zone = job_zone or get_timezone() or base_time.tzinfo`, and
    get_timezone() = HERMES_TIMEZONE env, else the profile's own config.yaml
    `timezone:` (hermes_time.py:83-107). Reading no-tz as UTC shifted every
    profile-inherit line by the profile offset (reviewer differential: 6 of
    96 profile-inherit cases, declared 0 of 40).
    """

    NY_1300Z_WINDOW = (datetime(2026, 12, 1, 13, 0, tzinfo=UTC),
                       datetime(2026, 12, 1, 13, 30, tzinfo=UTC))

    def _cfg(self, tmp_path, text):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(text)
        return cfg

    def test_no_tz_job_in_new_york_profile_fires_on_new_york_clock(self, tmp_path):
        # 2026-12-01 is EST (UTC-5): 08:00 local == 13:00 UTC.
        job = {"id": "j8", "enabled": True, "schedule": {"kind": "cron", "expr": "0 8 * * *"}}
        cfg = self._cfg(tmp_path, "timezone: America/New_York\n")
        assert gcc.missed_cron_jobs(_jobs(job), *self.NY_1300Z_WINDOW,
                                    profile_config=cfg) == ["j8"]

    def test_no_tz_job_outside_local_wall_clock_is_not_missed(self, tmp_path):
        # 04:00 EST == 09:00 UTC — outside a 13:00-16:00 UTC window. This is
        # the reviewer's 94d4ab304205 FALSE-PASS shape.
        job = {"id": "j4", "enabled": True, "schedule": {"kind": "cron", "expr": "0 4 * * *"}}
        cfg = self._cfg(tmp_path, "timezone: America/New_York\n")
        win = (datetime(2026, 12, 1, 13, 0, tzinfo=UTC), datetime(2026, 12, 1, 16, 0, tzinfo=UTC))
        assert gcc.missed_cron_jobs(_jobs(job), *win, profile_config=cfg) == []

    def test_env_timezone_outranks_config_for_launch_home(self, tmp_path, monkeypatch,
                                                          local_zone_utc):
        # HERMES_TIMEZONE still speaks for the process's OWN (launch) home:
        # env wins over that home's config.yaml (hermes_time order).
        proc = tmp_path / "proc-home"
        proc.mkdir()
        (proc / "config.yaml").write_text("timezone: America/New_York\n")
        monkeypatch.setenv("HERMES_HOME", str(proc))
        monkeypatch.setenv("HERMES_TIMEZONE", "UTC")
        job = {"id": "j8", "enabled": True, "schedule": {"kind": "cron", "expr": "0 8 * * *"}}
        assert gcc.missed_cron_jobs(_jobs(job), *self.NY_1300Z_WINDOW,
                                    profile_config=proc / "config.yaml") == []  # 08:00 UTC, not 13:00Z

    def test_env_timezone_never_leaks_into_routed_profile(self, tmp_path, monkeypatch,
                                                          local_zone_utc):
        # Round-3 finding A2: a routed profile's fire runs under multiplex
        # semantics (cron/plugin_api._home_scope -> routed_profile_fire), and
        # hermes_time._env_timezone returns "" there — HERMES_TIMEZONE holds
        # only the DEFAULT profile's value. Reviewer's one-input probe:
        # env=America/New_York + profile config WITHOUT a timezone key +
        # no-tz '0 9 * * *' + 13:00-16:00Z window -> []. The leak FALSE-MISSED
        # it (09:00 NY == 14:00Z); the true zone is server-local (09:00Z,
        # outside). r3-env-leak.py: 6 of 12 profile homes mismatched.
        routed = tmp_path / "profiles" / "zoneless"
        routed.mkdir(parents=True)
        cfg = routed / "config.yaml"
        cfg.write_text("# no timezone key\n")
        monkeypatch.setenv("HERMES_TIMEZONE", "America/New_York")
        job = {"id": "probe", "enabled": True, "schedule": {"kind": "cron", "expr": "0 9 * * *"}}
        assert gcc.missed_cron_jobs(_jobs(job),
                                    datetime(2026, 12, 1, 13, 0, tzinfo=UTC),
                                    datetime(2026, 12, 1, 16, 0, tzinfo=UTC),
                                    profile_config=cfg) == []

    def test_routed_profile_zone_is_server_local_under_env(self, tmp_path, monkeypatch,
                                                           local_zone_utc):
        # Unit seam (what r3-env-leak.py drives per home): zoneless profile
        # config + env set -> the resolved zone equals SERVER LOCAL, never
        # the env zone.
        routed = tmp_path / "profiles" / "guard-reviewer"
        routed.mkdir(parents=True)
        cfg = routed / "config.yaml"
        cfg.write_text("# no timezone key\n")
        monkeypatch.setenv("HERMES_TIMEZONE", "America/New_York")
        zone = gcc._profile_schedule_zone(cfg)
        ref = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        assert ref.astimezone(zone).strftime("%H:%M") == "12:00"  # local pinned UTC, not 07:00 NY

    def test_profile_config_timezone_wins_over_env_for_routed_profile(self, tmp_path, monkeypatch,
                                                                      local_zone_utc):
        # For a routed profile its own config is the FIRST link (env never
        # consulted), so a declared profile zone is never shadowed.
        routed = tmp_path / "profiles" / "tokyo"
        routed.mkdir(parents=True)
        cfg = routed / "config.yaml"
        cfg.write_text("timezone: Asia/Tokyo\n")
        monkeypatch.setenv("HERMES_TIMEZONE", "America/New_York")
        # 22:00 JST == 13:00 UTC — fires inside the 13:00-13:30Z window.
        job = {"id": "j22", "enabled": True, "schedule": {"kind": "cron", "expr": "0 22 * * *"}}
        assert gcc.missed_cron_jobs(_jobs(job), *self.NY_1300Z_WINDOW,
                                    profile_config=cfg) == ["j22"]

    def test_declared_job_timezone_outranks_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_TIMEZONE", "UTC")
        job = {"id": "j8", "enabled": True, "timezone": "America/New_York",
               "schedule": {"kind": "cron", "expr": "0 8 * * *"}}
        assert gcc.missed_cron_jobs(_jobs(job), *self.NY_1300Z_WINDOW) == ["j8"]

    def test_three_arg_call_uses_env_zone(self, tmp_path, monkeypatch):
        # The reviewer harness seam: missed_cron_jobs(payload, lo, hi) with no
        # config path — the process profile's effective zone must still apply.
        monkeypatch.setenv("HERMES_TIMEZONE", "America/New_York")
        job = {"id": "j8", "enabled": True, "schedule": {"kind": "cron", "expr": "0 8 * * *"}}
        assert gcc.missed_cron_jobs(_jobs(job), *self.NY_1300Z_WINDOW) == ["j8"]

    def test_three_arg_call_falls_back_to_process_home_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "proc-home"))
        (tmp_path / "proc-home").mkdir()
        (tmp_path / "proc-home" / "config.yaml").write_text("timezone: Asia/Kolkata\n")
        # 18:30 IST == 13:00 UTC.
        job = {"id": "j13", "enabled": True, "schedule": {"kind": "cron", "expr": "30 18 * * *"}}
        assert gcc.missed_cron_jobs(_jobs(job), *self.NY_1300Z_WINDOW) == ["j13"]

    def test_unparseable_profile_config_falls_back_never_drops_job(self, tmp_path):
        # A broken config must not silently change a job's fate to 'dropped':
        # the job is still assessed (chain falls through to server local).
        job = {"id": "jc", "enabled": True, "schedule": {"kind": "cron", "expr": "* * * * *"}}
        cfg = self._cfg(tmp_path, "timezone: [\n")
        assert gcc.missed_cron_jobs(_jobs(job), *self.NY_1300Z_WINDOW, profile_config=cfg) == ["jc"]


class TestC10PayloadWiring:
    def test_owner_label_is_profile_name_and_zone_is_per_payload(self, tmp_path):
        # Round-2 finding C: label was path.parent.parent.parent.name, which
        # for profiles/<name>/cron/jobs.json is 'profiles'. And round-2
        # finding A applied per payload: profiles can have DIFFERENT zones.
        hermes = tmp_path / ".hermes"
        ny = hermes / "profiles" / "newyork"
        (ny / "cron").mkdir(parents=True)
        (ny / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
            {"id": "j8", "enabled": True, "schedule": {"kind": "cron", "expr": "0 8 * * *"}}]}))
        (ny / "config.yaml").write_text("timezone: America/New_York\n")
        ut = hermes / "profiles" / "zoneless"
        (ut / "cron").mkdir(parents=True)
        (ut / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
            {"id": "j23", "enabled": True, "schedule": {"kind": "cron", "expr": "23 * * * *"}}]}))
        (ut / "config.yaml").write_text("timezone: UTC\n")
        ctx = _ctx(tmp_path, mode="dry-run",
                   death_ts=datetime(2026, 12, 1, 13, 0, tzinfo=UTC),
                   start_ts=datetime(2026, 12, 1, 13, 30, tzinfo=UTC))
        result = gcc.check_c10_missed_cron(ctx)
        assert result.status == "REPORT"
        assert "newyork:j8" in result.detail    # 08:00 EST == 13:00Z — inside window
        assert "zoneless:j23" in result.detail  # 13:23 UTC — inside window
        assert "profiles:" not in result.detail

    def test_env_zone_applies_to_launch_home_payload_only(self, tmp_path, monkeypatch,
                                                          local_zone_utc):
        # Round-3 finding A2 at the check_c10 wiring: HERMES_TIMEZONE may
        # resolve the LAUNCH HOME's own no-tz jobs but must never reach a
        # profiles/<p> payload. Same job/expression/window under both homes;
        # only the launch-home one lives in 09:00 EST == 14:00Z.
        hermes = tmp_path / ".hermes"
        (hermes / "cron").mkdir(parents=True)
        (hermes / "config.yaml").write_text("# no timezone key\n")
        (hermes / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
            {"id": "r9", "enabled": True, "schedule": {"kind": "cron", "expr": "0 9 * * *"}}]}))
        zl = hermes / "profiles" / "zoneless"
        (zl / "cron").mkdir(parents=True)
        (zl / "config.yaml").write_text("# no timezone key\n")
        (zl / "cron" / "jobs.json").write_text(json.dumps({"jobs": [
            {"id": "p9", "enabled": True, "schedule": {"kind": "cron", "expr": "0 9 * * *"}}]}))
        monkeypatch.setenv("HERMES_HOME", str(hermes))
        monkeypatch.setenv("HERMES_TIMEZONE", "America/New_York")
        ctx = _ctx(tmp_path, mode="dry-run",
                   death_ts=datetime(2026, 12, 1, 13, 0, tzinfo=UTC),
                   start_ts=datetime(2026, 12, 1, 16, 0, tzinfo=UTC))
        result = gcc.check_c10_missed_cron(ctx)
        assert "default:r9" in result.detail       # launch home: env NY -> 14:00Z, in window
        assert "zoneless:p9" not in result.detail  # routed: server-local 09:00Z, outside


# -- exit codes / idempotence / freshness ----------------------------------------


class TestMainExitCodes:
    def _fake(self, journal="journal_hard.json", start_ts=RESTART):
        return FakeRun(replies={
            "systemctl --user show": (_systemctl_stdout(start_ts), 0),
            "journalctl": (_journal_stdout(journal), 0),
        })

    def test_fresh_hard_kill_stops_at_the_freshness_gate(self, tmp_path):
        # Incident hours old (> --max-age-min): nothing is acted on, exit 10.
        rc = gcc.main(["--dry-run"], run=self._fake(), now=RESTART.replace(hour=12), home=tmp_path)
        assert rc == gcc.EXIT_NOTHING
        assert not (tmp_path / "state").exists()

    def test_detect_only_reports_fresh_and_exits_zero(self, tmp_path):
        rc = gcc.main(["--detect-only"], run=self._fake(), now=RESTART, home=tmp_path)
        assert rc == gcc.EXIT_OK

    def test_detect_only_of_stale_incident_exits_ten(self, tmp_path):
        # Restart at 05:34, "now" 06:35 -> 61 min old, above --max-age-min 30.
        rc = gcc.main(["--detect-only", "--max-age-min", "30"],
                      run=self._fake(), now=RESTART.replace(hour=6, minute=35), home=tmp_path)
        assert rc == gcc.EXIT_NOTHING

    def test_already_handled_incident_is_skipped(self, tmp_path):
        gcc.save_last_record(tmp_path / "state",
                             {"key": gcc.idempotence_key(3748900, RESTART.strftime("%a %Y-%m-%d %H:%M:%S UTC")),
                              "handled_at": NOW.isoformat()})
        rc = gcc.main(["--dry-run"], run=self._fake(), now=RESTART, home=tmp_path)
        assert rc == gcc.EXIT_NOTHING

    def test_graceful_death_exits_ten_before_any_check(self, tmp_path):
        run = self._fake(journal="journal_graceful.json")
        rc = gcc.main(["--dry-run"], run=run, now=RESTART, home=tmp_path)
        assert rc == gcc.EXIT_NOTHING
        assert all("journalctl" in " ".join(call) or "systemctl" in " ".join(call) for call in run.calls)

    def test_oom_death_writes_report_and_exits_twenty(self, tmp_path):
        report = tmp_path / "out.json"
        rc = gcc.main(["--dry-run", "--report", str(report)],
                      run=self._fake(journal="journal_oom.json"), now=RESTART, home=tmp_path)
        assert rc == gcc.EXIT_REPORTS
        payload = json.loads(report.read_text())
        assert payload["incident"]["class"] == "oom"
        assert (tmp_path / "state" / "gateway-crash-cleanup.log.jsonl").exists()

    def test_missing_unit_exits_error(self, tmp_path):
        rc = gcc.main(["--dry-run"], run=FakeRun(), now=RESTART, home=tmp_path)
        assert rc == gcc.EXIT_ERROR
