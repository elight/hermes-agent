"""The picker says which models the circuit breaker has benched (t_48cfee67).

The stale-call breaker aborts a session's calls to an unresponsive provider, but the
``model.options`` payload still showed those models as ordinary selectable rows. These
tests drive the real payload builder against a bench shadow in a temp home and pin the
row shape clients read: ``row["breaker"]["models"][model] = {"opened_at": ISO,
"backoff_until": ISO}`` — state, never a pre-rendered string.
"""

import json
import time
from datetime import datetime

import pytest

from hermes_cli.inventory import build_model_options_payload, load_picker_context


@pytest.fixture
def custom_home(tmp_path, monkeypatch):
    """A home whose only provider is one custom endpoint shaped like the gpud gateway."""
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text(
        "model:\n  provider: nous\n  default: test-model\n"
        "providers:\n  gpud:\n    name: llmbox 3090 (gpud)\n"
        "    api: http://127.0.0.1:9/v1\n    transport: chat_completions\n"
        "    models:\n    - claude-sub/sonnet-5.5\n    - claude-sub/opus-5.5\n")
    return home


def _write_benches(home, benches):
    (home / "model_breaker.json").write_text(json.dumps({"version": 1, "benches": benches}))


def _row(payload, slug):
    return next(r for r in payload["providers"] if r["slug"] == slug)


def test_row_without_a_bench_says_nothing(custom_home):
    payload = build_model_options_payload(load_picker_context())
    row = _row(payload, "gpud")
    assert "breaker" not in row or row.get("breaker") is None


def test_open_bench_tags_only_its_own_model(custom_home):
    now = time.time()
    _write_benches(custom_home, [
        {"provider": "custom:gpud", "model": "claude-sub/sonnet-5.5", "streak": 5,
         "opened_at": now - 60, "backoff_until": now + 240}])

    row = _row(build_model_options_payload(load_picker_context()), "gpud")

    assert set(row["breaker"]["models"]) == {"claude-sub/sonnet-5.5"}, \
        "opus still works and must not be tagged"
    entry = row["breaker"]["models"]["claude-sub/sonnet-5.5"]
    assert datetime.fromisoformat(entry["backoff_until"]).timestamp() == pytest.approx(now + 240, abs=1)
    assert datetime.fromisoformat(entry["opened_at"]).timestamp() == pytest.approx(now - 60, abs=1)


def test_expired_bench_is_gone_from_the_payload(custom_home):
    now = time.time()
    _write_benches(custom_home, [
        {"provider": "custom:gpud", "model": "claude-sub/sonnet-5.5", "streak": 5,
         "opened_at": now - 600, "backoff_until": now - 1}])

    row = _row(build_model_options_payload(load_picker_context()), "gpud")
    assert not row.get("breaker")


def test_bench_on_an_unknown_model_or_provider_is_dropped_not_fabricated(custom_home):
    now = time.time()
    _write_benches(custom_home, [
        {"provider": "custom:nosuchprovider", "model": "claude-sub/sonnet-5.5", "streak": 5,
         "opened_at": now - 60, "backoff_until": now + 240},
        {"provider": "custom:gpud", "model": "totally/unknown-model", "streak": 5,
         "opened_at": now - 60, "backoff_until": now + 240}])

    row = _row(build_model_options_payload(load_picker_context()), "gpud")
    assert not row.get("breaker") or not row["breaker"]["models"]


def test_corrupt_bench_file_never_fails_the_catalog(custom_home):
    (custom_home / "model_breaker.json").write_text("}}} broken")
    payload = build_model_options_payload(load_picker_context())
    assert _row(payload, "gpud")["models"], "catalog must still build its rows"


def test_malformed_bench_entries_are_skipped(custom_home):
    now = time.time()
    _write_benches(custom_home, [
        {"provider": "custom:gpud"},  # no model / no timestamps
        {"provider": "custom:gpud", "model": "claude-sub/opus-5.5", "streak": 3,
         "opened_at": now - 10, "backoff_until": now + 290}])

    row = _row(build_model_options_payload(load_picker_context()), "gpud")
    assert set(row["breaker"]["models"]) == {"claude-sub/opus-5.5"}
