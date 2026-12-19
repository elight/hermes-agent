"""Golden-string contract for the ``gateway_start`` boot event (t_58a862e7).

The exact emitted line is a contract with the llmbox journal shipper's content gate
(llmbox ``tools/hermes_log_ship.py``): it parses as logfmt through and through with
only gate-safe field values, which is what lets it ship at all (the shipper's logfmt
"forward door"). The golden below was run through that gate's classifier and shipped;
changing any byte here changes what Loki can query, so re-take the gate receipt with
any edit.
"""

from __future__ import annotations

import sys

import pytest
from hermes_cli import version_info
from gateway import boot_event
from hermes_cli.version_info import VersionInfo

_FULL_SHA = "0123456789abcdef0123456789abcdef01234567"


def _info(**overrides) -> VersionInfo:
    kwargs = {
        "base_version": "2026.12.1",
        "derived_version": "2026.12.1+3.g0123456",
        "distance": 3,
        "commit": _FULL_SHA,
        "branch": "main",
        "source": "git",
    }
    kwargs.update(overrides)
    return VersionInfo(**kwargs)


@pytest.fixture
def booted_home(monkeypatch):
    """Deterministic identity and pid; capsys owns the stderr stream."""
    monkeypatch.setattr(version_info, "get_version_info", lambda: _info())
    monkeypatch.setattr(boot_event.os, "getpid", lambda: 4242)


def test_golden_boot_line(capsys, booted_home):
    """The exact byte string a gateway boot writes -- the shipper-contract golden."""
    boot_event.emit_gateway_start_event()
    captured = capsys.readouterr()
    assert captured.err == (
        "event=gateway_start level=info version=2026.12.1 commit=0123456789ab pid=4242\n"
    )
    assert captured.out == ""


def test_commit_field_is_compact_hex(capsys, booted_home):
    """A full 40-hex sha trips the shipper's long-hex-blob redactor; 12 hex must not."""
    boot_event.emit_gateway_start_event()
    fields = dict(kv.split("=", 1) for kv in capsys.readouterr().err.strip().split(" "))
    assert fields["commit"] == _FULL_SHA[: boot_event._COMMIT_WIDTH]
    assert len(fields["commit"]) == 12


def test_missing_commit_omits_the_field(capsys, monkeypatch):
    monkeypatch.setattr(version_info, "get_version_info", lambda: _info(commit=None))
    monkeypatch.setattr(boot_event.os, "getpid", lambda: 7)
    boot_event.emit_gateway_start_event()
    assert capsys.readouterr().err == "event=gateway_start level=info version=2026.12.1 pid=7\n"


@pytest.mark.parametrize("exc", [OSError("no git"), ValueError("bad stamp"), ImportError("no pkg")])
def test_identity_failure_never_breaks_boot(capsys, monkeypatch, exc):
    """Boot must never fail over observability: version/commit drop out, the record ships."""

    def _boom() -> VersionInfo:
        raise exc

    monkeypatch.setattr(version_info, "get_version_info", _boom)
    monkeypatch.setattr(boot_event.os, "getpid", lambda: 9)
    boot_event.emit_gateway_start_event()
    assert capsys.readouterr().err == "event=gateway_start level=info pid=9\n"


def test_broken_stderr_is_swallowed(booted_home, monkeypatch):
    class _Exploding:
        def write(self, _s):
            raise OSError("stderr is closed")

    monkeypatch.setattr(sys, "stderr", _Exploding())
    boot_event.emit_gateway_start_event()  # must not raise
