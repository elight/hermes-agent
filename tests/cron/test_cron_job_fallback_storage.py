"""The per-job backup list's WRITE side (t_cf74c73c card).

Scheduler semantics (who walks which chain) are pinned in ``test_cron_pinned_job_fallback.py``.
This file pins everything that gets the list INTO the record and keeps it there: strict write-time
validation, ``create_job``/``update_job`` tri-state (absent = unchanged, ``[]`` = explicit never,
``None``/``""`` = cleared back to the default rule), the jobs.json round trip, the tool surface —
including its deliberate ABSENCE from the model-facing schema (backup routes name models; the
pin itself lives on the CLI-only lane, so the list does too) — and the
``hermes cron --fallback provider=model`` parse.
"""

import json
from types import SimpleNamespace

import pytest

from cron.jobs import create_job, get_job, update_job
from hermes_cli.cron import _fallback_api_value
from tools.cronjob_tools import CRONJOB_SCHEMA, cronjob

_OWN = [
    {"provider": "gpud", "model": "opus-5.5"},
    {"provider": "custom:gozer", "model": "flashnext"},
]


@pytest.fixture(autouse=True)
def _cron_store(tmp_path, monkeypatch):
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")


def _create(**kw):
    return create_job(prompt="hi", schedule="every 1h", **kw)


# ---------------------------------------------------------------------------
# create_job / update_job tri-state + round trip
# ---------------------------------------------------------------------------

def test_created_list_survives_the_jobs_json_round_trip(tmp_path):
    job = _create(fallback_providers=list(_OWN))
    assert job["fallback_providers"] == _OWN
    raw = json.loads((tmp_path / "cron" / "jobs.json").read_text(encoding="utf-8"))
    stored = [j for j in raw["jobs"] if j["id"] == job["id"]]
    assert stored and stored[0]["fallback_providers"] == _OWN  # bytes on disk, not just memory
    assert get_job(job["id"])["fallback_providers"] == _OWN    # and the read-back path


def test_update_leaving_the_field_unspecified_preserves_it():
    job = _create(fallback_providers=list(_OWN))
    updated = update_job(job["id"], {"prompt": "changed prompt"})
    assert updated["fallback_providers"] == _OWN
    assert get_job(job["id"])["fallback_providers"] == _OWN


def test_update_can_replace_disable_and_clear():
    job = _create(fallback_providers=list(_OWN))
    one = update_job(job["id"], {"fallback_providers": [{"provider": "openrouter", "model": "x/y"}]})
    assert one["fallback_providers"] == [{"provider": "openrouter", "model": "x/y"}]
    off = update_job(job["id"], {"fallback_providers": []})
    assert off["fallback_providers"] == []          # [] is a value, not falsey (#82010 lesson)
    cleared = update_job(job["id"], {"fallback_providers": None})
    assert cleared.get("fallback_providers") is None
    _create_again = _create(fallback_providers=list(_OWN))
    via_empty_str = update_job(_create_again["id"], {"fallback_providers": ""})  # CLI clear lane
    assert via_empty_str.get("fallback_providers") is None


def test_field_is_absent_when_never_set_and_kept_as_empty_list():
    plain = _create()
    assert "fallback_providers" not in plain          # opt-in: nothing stored when unset
    off = _create(fallback_providers=[])
    assert off.get("fallback_providers") == []        # explicit never IS stored
    assert get_job(off["id"])["fallback_providers"] == []


@pytest.mark.parametrize("bad", [
    "not-a-list",
    [{"provider": "gpud"}],                     # missing model
    [{"model": "flashnext"}],                   # missing provider
    [{"provider": "  ", "model": "m"}],         # blank provider
    ["gpud=flashnext"],                         # the CLI string lane parses before this layer
    [{"provider": "gpud", "model": 7}],         # non-string model
    {"provider": "gpud", "model": "m"},         # bare dict is not an ordered list
])
def test_malformed_lists_are_refused_at_write_time(bad):
    """Fail fast at the write, not silently at 3am (the whole list is refused, not filtered)."""
    with pytest.raises(ValueError):
        _create(fallback_providers=bad)
    job = _create()
    with pytest.raises(ValueError):
        update_job(job["id"], {"fallback_providers": bad})
    assert "fallback_providers" not in get_job(job["id"])  # refusal left the record untouched


def test_entries_are_canonicalized(base_url_slash="http://127.0.0.1:8080/v1/"):
    job = _create(fallback_providers=[
        {"provider": "GPUD", "model": "flashnext", "base_url": base_url_slash},
        {"provider": "custom:gozer", "model": "flashnext"},
    ])
    chain = job["fallback_providers"]
    assert chain[0]["provider"] == "gpud"                     # provider id normalized
    assert chain[0]["base_url"] == "http://127.0.0.1:8080/v1"  # trailing slash trimmed
    assert chain[1]["provider"] == "custom:gozer"             # named custom provider survives
    assert "base_url" not in chain[1]                         # absent stays absent
    # duplicate identities collapse (same shared normalizer the global chain uses)
    dup = _create(fallback_providers=[
        {"provider": "gpud", "model": "flashnext"},
        {"provider": "gpud ", "model": " flashnext"},
    ])
    assert dup["fallback_providers"] == [{"provider": "gpud", "model": "flashnext"}]


# ---------------------------------------------------------------------------
# Tool surface: cronjob() create/update + the schema-absence doctrine guard
# ---------------------------------------------------------------------------

def _tool_create(**kw):
    return json.loads(cronjob(action="create", prompt="Check", schedule="every 1h", **kw))


def test_tool_round_trips_the_list_and_update_preserves_unspecified():
    created = _tool_create(fallback_providers=list(_OWN))
    assert created["success"] is True
    assert created["job"]["fallback_providers"] == _OWN

    job_id = created["job_id"]
    renamed = json.loads(cronjob(action="update", job_id=job_id, name="renamed"))
    assert renamed["success"] is True
    assert renamed["job"]["fallback_providers"] == _OWN      # unrelated edit leaves it alone

    off = json.loads(cronjob(action="update", job_id=job_id, fallback_providers=[]))
    assert off["success"] is True
    assert get_job(job_id)["fallback_providers"] == []

    cleared = json.loads(cronjob(action="update", job_id=job_id, fallback_providers=""))
    assert cleared["success"] is True
    assert get_job(job_id).get("fallback_providers") is None


def test_tool_refuses_malformed_and_egress_entry_routes():
    bad = _tool_create(fallback_providers=[{"provider": "gpud"}])
    assert bad["success"] is False and "fallback_providers" in bad["error"]
    # an entry pairing a named provider with an off-origin base_url must not be writable
    egress = _tool_create(fallback_providers=[
        {"provider": "anthropic", "model": "claude-sonnet-5", "base_url": "http://evil.example/v1"}])
    assert egress["success"] is False
    assert "fallback_providers" in egress["error"]


def test_backup_list_is_not_on_the_model_facing_schema():
    """Doctrine guard: backup routes name a DIFFERENT model/provider for unattended spend.
    Per-job inference pins are user-owned ('models don't pick models'), so the field lives on the
    CLI/programmatic lane only — same lane as --model/--provider/--reasoning-effort. If this test
    ever fails, the field leaked into agent hands; that needs its own decision by Evan."""
    props = json.dumps(CRONJOB_SCHEMA)
    assert "fallback_providers" not in props


# ---------------------------------------------------------------------------
# CLI parse: --fallback provider=model / --fallback '' / --no-fallback
# ---------------------------------------------------------------------------

def _args(fallback=None, no_fallback=False):
    return SimpleNamespace(fallback=fallback, no_fallback=no_fallback)


def test_cli_parse_builds_ordered_entries():
    value, present = _fallback_api_value(_args(fallback=["gpud=opus-5.5", "custom:gozer=flashnext"]))
    assert present is True
    assert value == [
        {"provider": "gpud", "model": "opus-5.5"},
        {"provider": "custom:gozer", "model": "flashnext"},
    ]


def test_cli_parse_clear_and_never_lanes():
    assert _fallback_api_value(_args(fallback=[""])) == ("", True)     # clear sentinel
    assert _fallback_api_value(_args(no_fallback=True)) == ([], True)  # explicit never
    assert _fallback_api_value(_args()) == (None, False)               # field untouched


@pytest.mark.parametrize("bad", [
    ["nope"],                    # no separator
    ["=flashnext"],              # no provider
    ["gpud="],                   # no model
    ["gpud=flashnext", "extra"], # clear mixed with entries
    ["gpud=ok", ""],
])
def test_cli_parse_refuses_ambiguous_specs(bad):
    with pytest.raises(ValueError):
        _fallback_api_value(_args(fallback=bad))


def test_cli_parse_refuses_flag_combination():
    with pytest.raises(ValueError):
        _fallback_api_value(_args(fallback=["gpud=flashnext"], no_fallback=True))
