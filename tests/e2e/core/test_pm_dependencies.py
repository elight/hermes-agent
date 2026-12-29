"""Behaviour contracts for the PM tool-store detection in _pm_dependencies.

The e2e helpers only prepare PM tools when the running interpreter was
built on a PM-selected interpreter: a ``facts.json`` beside its base
prefix names the selected tool store. Venvs built by ``uv venv`` (the
suite runner's cache environments) or system/Nix interpreters have no
such file, so tests that assert on the PM toolchain must skip there
instead of reporting an environment property as a product failure.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests.e2e.core import _pm_dependencies


def _patch_interpreter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                       *, venv: bool = True, facts: bool = True) -> tuple[Path, Path]:
    """Point sys.prefix/sys.base_prefix at ``tools/python-...`` + ``venv/`` under tmp_path."""
    store = tmp_path / "tools"
    base_prefix = store / "python-3.14.9"
    base_prefix.mkdir(parents=True)
    if facts:
        (store / "facts.json").write_text('{"schema": 1, "packages": {}}', encoding="utf-8")
    test_venv = tmp_path / "venv"
    test_venv.mkdir()
    if venv:
        (test_venv / "pyvenv.cfg").write_text("home = /nowhere/bin\n", encoding="utf-8")
    monkeypatch.setattr(sys, "prefix", str(test_venv))
    monkeypatch.setattr(sys, "base_prefix", str(base_prefix))
    return test_venv, base_prefix


def test_has_pm_tool_store_when_venv_and_facts_beside_base_prefix(monkeypatch, tmp_path):
    _patch_interpreter(monkeypatch, tmp_path)
    assert _pm_dependencies.has_pm_tool_store() is True


def test_has_pm_tool_store_false_when_facts_missing_uv_built(monkeypatch, tmp_path):
    """A uv-built venv's base prefix (e.g. ~/.local/share/uv/python/...) has no facts.json."""
    _patch_interpreter(monkeypatch, tmp_path, facts=False)
    assert _pm_dependencies.has_pm_tool_store() is False


def test_has_pm_tool_store_false_when_not_a_venv(monkeypatch, tmp_path):
    _patch_interpreter(monkeypatch, tmp_path, venv=False)
    assert _pm_dependencies.has_pm_tool_store() is False


def test_prepare_test_tools_returns_none_without_a_pm_store(monkeypatch, tmp_path):
    _patch_interpreter(monkeypatch, tmp_path, facts=False)
    assert _pm_dependencies._prepare_test_tools() is None
