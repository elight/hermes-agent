"""The launch currency probe reads the checker in-process when it can.

Boot asked the same question twice per launch (``prepare_launch`` and ``check_runtime``)
and the client's worker round-trip cost ~1.2 s of child startup each time (card
t_fa5d1f82, measured 2026-12-07). The subprocess must remain the authority for every
process where the direct read is not available — a cold runtime keeps its exact answers.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

import pm
import pm.install
from pm import client, paths
from pm.package import InstallError


@pytest.fixture
def calls():
    return {"request": [], "direct": []}


@pytest.fixture
def fake_request(monkeypatch, calls):
    def _request(op, payload, *, project_root=None):
        calls["request"].append((op, payload, project_root))
        return True

    monkeypatch.setattr(client, "_request", _request)
    return _request


def test_repo_root_probe_reads_direct_without_a_child(monkeypatch, calls):
    def fake_direct(*, extras=None, plugins=None, project_root=None):
        calls["direct"].append((extras, plugins, project_root))
        return False

    monkeypatch.setattr(pm.install, "venv_is_current", fake_direct)
    assert client.venv_is_current(extras=["anthropic"], project_root=paths.repo_root()) is False
    assert calls["direct"] == [(["anthropic"], None, paths.repo_root())]
    assert calls["request"] == []  # no worker was spawned


def test_none_project_root_is_also_this_repo(monkeypatch, calls):
    monkeypatch.setattr(pm.install, "venv_is_current",
                        lambda **kw: (calls["direct"].append(kw), True)[1])
    assert client.venv_is_current() is True
    assert calls["request"] == []


def test_other_project_roots_keep_the_child(calls, fake_request, tmp_path):
    # The direct read only ever speaks for this repo's checker; foreign roots unchanged.
    other = tmp_path / "someone-else"
    other.mkdir()
    assert client.venv_is_current(project_root=other) is True
    assert [op for op, _, _ in calls["request"]] == ["venv_is_current"]


def test_unimportable_checker_falls_back_to_the_child(monkeypatch, calls, fake_request):
    monkeypatch.setitem(sys.modules, "pm.install", None)
    assert client.venv_is_current() is True
    assert calls["request"]  # today's cold-bootstrap path is untouched


def test_invalid_recorded_state_fails_loudly_instead_of_falling_back(monkeypatch, calls, fake_request):
    """Corrupt evidence must surface as a failure, never be re-asked and soften to an answer.

    The currency gate test (tests/hermes_cli/test_venv_sync_currency.py) pins rc=1
    'failed' for an invalid facts file; a fallback here would paper over it as
    'would-sync' from the child.
    """
    def broken(**kw):
        raise ValueError("invalid recorded dependency state")

    monkeypatch.setattr(pm.install, "venv_is_current", broken)
    with pytest.raises(ValueError, match="invalid recorded dependency state"):
        client.venv_is_current()
    assert not calls["request"]  # the child is never asked to wash out the corruption


def test_cold_runtime_false_survives_a_direct_failure(monkeypatch):
    monkeypatch.setattr(pm.install, "venv_is_current",
                        lambda **kw: (_ for _ in ()).throw(ImportError("no deps yet")))

    def refuse(op, payload, *, project_root=None):
        raise InstallError("pm-runtime", "no ready PM", "install it")

    monkeypatch.setattr(client, "_request", refuse)
    assert client.venv_is_current() is False  # currency cannot be established
