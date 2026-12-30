"""Pinned cron routes must not borrow the global warm fallback chain."""
from cron.scheduler import _CronJobConfig, _resolve_job_runtime


def _runtime(**kwargs):
    return {
        "provider": "custom",
        "requested_provider": kwargs.get("requested"),
        "base_url": "http://llmbox.test/v1",
        "api_key": "test-key",
        "api_mode": "chat_completions",
    }


def _resolve(monkeypatch, job):
    seen = []

    def resolve(**kwargs):
        seen.append(kwargs)
        return _runtime(**kwargs)

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", resolve)
    config = _CronJobConfig(
        cfg={"fallback_providers": [{"provider": "custom:gpud", "model": "llmbox:warm"}]},
        model="cachyos:warm",
        model_cfg={},
        cron_default_provider="",
    )
    _resolve_job_runtime(job, "warm-job", config)
    return seen


def test_pinned_cron_warm_route_gets_no_ambient_fallback(monkeypatch):
    seen = _resolve(
        monkeypatch,
        {"id": "warm-job", "model": "cachyos:warm", "provider": "custom:gpud-cachyos"},
    )

    assert seen[0].get("fallback_entries") == []


def test_unpinned_cron_warm_route_inherits_global_fallback(monkeypatch):
    seen = _resolve(monkeypatch, {"id": "warm-job"})

    assert seen[0].get("fallback_entries") == [
        {"provider": "custom:gpud", "model": "llmbox:warm"}
    ]
