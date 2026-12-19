"""Full-suite lanes fail, not skip, when the host loses an external binary.

The shared ``source_checkout`` fixture (used by ``test_source_build``,
``test_tui_npm_install`` and ``test_desktop_source_build``) and the four
tmux-driven live CLI tests in ``tests/hermes_cli`` run in every full-suite
run: the canonical ``scripts/run_tests.sh``, and (since 2026-12-15, t_7c616cfd)
the daily changed-tests digest on direwolf and the weekly full-suite run on
gozer — the Woodpecker ``nmm-suite`` lane these used to run in is retired. On a
developer box a missing binary may skip; under ``CI`` a skip would be green
over zero coverage, so ``require_tool`` fails instead. ``run_tests.sh``
forwards ``CI`` to every test subprocess, so this holds under the canonical
runner.

The narrower ``require_tmux()`` in ``tests/e2e/core/cli_tmux/_classic.py`` is
the dedicated e2e-lane contract (it also requires ``HERMES_E2E_REQUIRE_TUI=1``
to fail, because only that job commits to tmux) and is governed by
``tests/ci/test_e2e_tmux_required.py``; it stays untouched.
"""

from __future__ import annotations

import pytest

from tests.fixtures import tool_gates


def _without(monkeypatch, name: str, ci: str | None) -> None:
    monkeypatch.setattr(tool_gates.shutil, "which", lambda b: None if b == name else "/bin/x")
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)


def test_missing_binary_fails_under_ci(monkeypatch):
    _without(monkeypatch, "tmux", "true")
    with pytest.raises(pytest.fail.Exception, match="tmux"):
        tool_gates.require_tool("tmux", "the live CLI session runs in tmux")


@pytest.mark.parametrize("ci", [None, ""])
def test_missing_binary_skips_outside_ci(monkeypatch, ci):
    _without(monkeypatch, "pnpm", ci)
    with pytest.raises(pytest.skip.Exception):
        tool_gates.require_tool("pnpm", "the build drives node-deps.mjs")


def test_present_binary_returns_even_under_ci(monkeypatch):
    monkeypatch.setattr(tool_gates.shutil, "which", lambda b: "/usr/bin/tmux")
    monkeypatch.setenv("CI", "true")
    assert tool_gates.require_tool("tmux", "the live CLI session runs in tmux") == "/usr/bin/tmux"
