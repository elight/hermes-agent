"""Two repair/install failure modes a wiped ``installs/<key>/environments/`` exposed.

When the generation directories were removed under a recorded selection, ``pm install``
died with a raw FileNotFoundError on the recorded ``resolved_lock`` (no recovery hint,
no re-resolve), and ``pm repair`` refused with a message that did not name the lock it
could not find. Both made a fleet-wide dead loop undiagnosable from its own reports.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pm.environments import install_state_dir, runtime_facts_path
from pm.lock import Facts
from pm.package import InstallError
from pm.packages import Venv

GENERATION = "0" * 32


class _StubEnvironment:
    """The prepared-engine seam: apply() may only touch the toolchain through it here."""

    def __init__(self):
        self.python = Path(sys.executable)
        self.env = {}

    def create(self) -> None:
        pass

    def check(self, resolved_lock: Path) -> None:
        pass

    def sync(self, root: Path, **kwargs) -> None:
        pass


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A checkout whose facts.json records a generation that no longer exists."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0"\n', encoding="utf-8")
    (root / "uv.lock").write_text('version = 1\n\n[[package]]\nname = "x"\nversion = "0"\n',
                                  encoding="utf-8")
    gone = install_state_dir(root) / "environments" / GENERATION
    Facts(runtime_facts_path(root)).record_state(
        "venv", "stamp", ["web"], environment=gone / "venv", resolved_lock=gone / "workspace" / "uv.lock")
    monkeypatch.setattr("pm.environment.managed_environment", lambda candidate, **kwargs: _StubEnvironment())
    monkeypatch.setattr("pm.native_build.source_build_environment", lambda project: {})
    return root


def _recorded_lock(project: Path) -> Path:
    fact = json.loads(runtime_facts_path(project).read_text(encoding="utf-8"))["packages"]["venv"]
    return Path(fact["resolved_lock"])


def test_repair_refusal_names_the_missing_lock(project):
    """The refusal is right (rebuilding without the recorded lock would silently drop the
    plugins it replays), but an operator cannot act on a refusal that hides which path is
    missing — and which marker now holds the retries."""
    recorded = _recorded_lock(project)

    with pytest.raises(InstallError) as raised:
        Venv(project).apply(["web"], repair=True)

    assert str(recorded) in str(raised.value)


def test_install_re_resolves_from_the_checkout_when_the_recorded_lock_is_gone(project, monkeypatch,
                                                                              capsys):
    """Members plus a recorded lock seed a generation from the replay workspace; when that
    workspace was wiped, the seed was read anyway and uv install crashed with a raw
    FileNotFoundError. The build must fall back to the checkout's own sources and say so."""
    captured: dict = {}

    def fake_lock_and_sync(members, extras, *, root, seed_lock, environment, frozen, replay,
                           source, upgrade=()):
        captured["seed"] = seed_lock
        root.mkdir(parents=True)
        root.joinpath("uv.lock").write_bytes(seed_lock.read_bytes())

    monkeypatch.setattr("pm.workspace.lock_and_sync", fake_lock_and_sync)

    result = Venv(project).apply(["web"], plugin_dirs=[project], explicit=True)

    assert captured["seed"] == project / "uv.lock"
    assert result["resolved_lock"].name == "uv.lock"
    assert "re-resolving" in capsys.readouterr().err


def test_a_still_present_recorded_lock_still_seeds_the_build(project, monkeypatch, capsys):
    """The fallback must not degrade the healthy path: a recorded lock that exists keeps
    seeding the replay, plugin pins included."""
    recorded = _recorded_lock(project)
    recorded.parent.mkdir(parents=True)
    recorded.write_text('version = 1\n\n[[package]]\nname = "plugin-only"\nversion = "9"\n',
                        encoding="utf-8")
    captured: dict = {}

    def fake_lock_and_sync(members, extras, *, root, seed_lock, environment, frozen, replay,
                           source, upgrade=()):
        captured["seed"] = seed_lock
        root.mkdir(parents=True)
        root.joinpath("uv.lock").write_bytes(seed_lock.read_bytes())

    monkeypatch.setattr("pm.workspace.lock_and_sync", fake_lock_and_sync)
    monkeypatch.setattr("pm.workspace.core_lock_upgrades", lambda *args, **kwargs: [])

    Venv(project).apply(["web"], plugin_dirs=[project], explicit=True)

    assert captured["seed"] == recorded
    assert "re-resolving" not in capsys.readouterr().err
