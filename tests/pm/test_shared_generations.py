"""Content-keyed, immutable dependency generations shared across checkouts of one repo.

With ``worktrees.shared_dependency_generations`` enabled (or ``HERMES_SHARED_GENERATIONS=1``),
a generation lives at ``installs/generations/<fingerprint>/`` where the fingerprint is the
install's ``expected_stamp`` (python pin + uv.lock + layout + extras + member content). N
checkouts resolving to one fingerprint share one generation; it is immutable once published
(``.published`` marker), so sharing can never yank files out from under a live worker.

These tests fake the uv build (``lock_and_sync``/``managed_environment``) and drive the real
fingerprint, publish, reuse, selection, repair-degrade, lease and reclaim logic.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli.runtime_state import lease_dirs, lease_directory
from pm.environments import install_state_dir, installs_root, runtime_facts_path, shared_generation_root
from pm.filesystem import lock_fd
from pm.generations import (
    collect_shared_generations,
    generation_lock,
    is_published,
    shared_generations_enabled,
)
from pm.packages import Venv


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A data root, shared generations ON, and two checkouts with byte-identical inputs."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HERMES_SHARED_GENERATIONS", "1")
    checkouts = []
    for name in ("checkout-a", "checkout-b"):
        project = tmp_path / name
        project.mkdir()
        (project / "uv.lock").write_text('version = 1\n# lock v1\n', encoding="utf-8")
        (project / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "1.0"\ndependencies = []\n', encoding="utf-8")
        checkouts.append(project)
    return checkouts


@pytest.fixture
def fake_build(monkeypatch):
    """Replace the uv toolchain with a recorder: builds create workspace/venv, validate probes read."""
    calls = {"sync": [], "validate": []}

    class FakeEnvironment:
        def __init__(self, destination):
            self.destination = destination
            self.python = Path(sys.executable)
            self.env = dict(os.environ)

        def create(self):
            (self.destination / "pyvenv.cfg").parent.mkdir(parents=True, exist_ok=True)
            (self.destination / "pyvenv.cfg").write_text("version = 3.14\n", encoding="utf-8")

        def check(self, lock):
            assert lock.is_file()

    def fake_managed_environment(destination, **kwargs):
        return FakeEnvironment(Path(destination))

    def fake_lock_and_sync(members, extras, *, root, seed_lock, frozen, replay, source,
                           environment, upgrade=()):
        calls["sync"].append(str(root))
        root.mkdir(parents=True, exist_ok=True)
        (root / "pyproject.toml").write_text((Path(source) / "pyproject.toml").read_text(encoding="utf-8"),
                                             encoding="utf-8")
        (root / "uv.lock").write_text("# resolved\n", encoding="utf-8")

    def fake_validate(command, *, env, cwd):
        cwd = Path(cwd)
        calls["validate"].append(str(cwd))
        if (cwd / ".fail-validate").exists():
            # The exception the REAL validate_environment raises on rc != 0 (pm/recovery.py);
            # a generic RuntimeError here once hid behind a blind `except Exception`, which
            # round-3 review narrowed to corruption-shaped classes only.
            from pm.package import InstallError
            raise InstallError("venv", "startup validation failed: probe refused")

    monkeypatch.setattr("pm.environment.managed_environment", fake_managed_environment)
    monkeypatch.setattr("pm.workspace.lock_and_sync", fake_lock_and_sync)
    monkeypatch.setattr("pm.recovery.validate_environment", fake_validate)
    # source_build_environment is deliberately NOT faked: it returns None on every host that
    # is not win32-arm64, and the probe must survive that None (dict(None) crashed the probe
    # on Linux and wiped shared generations in place -- review round 1, finding 1).
    monkeypatch.setattr("pm.plugins_state.enabled_plugins_ordered", lambda **kwargs: [])
    monkeypatch.setattr("pm.workspace.build_member_dirs", lambda extras, python=None: [])
    return calls


def _hold(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    assert lock_fd(fd, wait=False)
    return fd


# ---------------------------------------------------------------- flag

def test_flag_off_by_default(monkeypatch):
    monkeypatch.delenv("HERMES_SHARED_GENERATIONS", raising=False)
    assert shared_generations_enabled() is False


def test_flag_env_enables_and_disables(monkeypatch):
    monkeypatch.setenv("HERMES_SHARED_GENERATIONS", "1")
    assert shared_generations_enabled() is True
    monkeypatch.setenv("HERMES_SHARED_GENERATIONS", "0")
    assert shared_generations_enabled() is False


def test_flag_config_key_enables(monkeypatch):
    monkeypatch.delenv("HERMES_SHARED_GENERATIONS", raising=False)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly",
                        lambda *a, **k: {"worktrees": {"shared_dependency_generations": True}})
    assert shared_generations_enabled() is True


# ---------------------------------------------------------------- build / reuse

def test_two_checkouts_share_one_published_generation(home, fake_build, caplog):
    import logging

    from pm.packages import LOG as pm_log
    a, b = home
    with caplog.at_level(logging.INFO, logger=pm_log.name):
        result_a = Venv(a).apply([])
    environment_a = Path(result_a["environment"])
    pool = shared_generation_root()
    assert environment_a.is_relative_to(pool)
    generation = environment_a.parent
    assert is_published(generation)
    assert generation.name == Venv(a).expected_stamp([])
    assert len(fake_build["sync"]) == 1

    with caplog.at_level(logging.INFO, logger=pm_log.name):
        result_b = Venv(b).apply([])
    assert Path(result_b["environment"]) == environment_a
    assert Path(result_b["resolved_lock"]) == Path(result_a["resolved_lock"])
    assert "reused shared dependency generation" in caplog.text
    assert set(result_b) == {"environment", "resolved_lock"}  # _commit_selection splats it into record_state
    assert len(fake_build["sync"]) == 1  # one build, one generation, two users


def test_changed_lock_publishes_a_second_generation(home, fake_build):
    a, b = home
    environment_a = Path(Venv(a).apply([])["environment"])
    (b / "uv.lock").write_text('version = 1\n# lock v2\n', encoding="utf-8")
    environment_b = Path(Venv(b).apply([])["environment"])
    assert environment_b != environment_a
    assert environment_b.parent.is_dir() and environment_a.parent.is_dir()
    assert len(fake_build["sync"]) == 2


def test_flag_off_keeps_private_uuid_generations(home, fake_build, monkeypatch):
    monkeypatch.setenv("HERMES_SHARED_GENERATIONS", "0")
    a, b = home
    environment_a = Path(Venv(a).apply([])["environment"])
    environment_b = Path(Venv(b).apply([])["environment"])
    assert environment_a != environment_b
    for project, environment in ((a, environment_a), (b, environment_b)):
        assert environment.is_relative_to(install_state_dir(project) / "environments")
    assert not shared_generation_root().exists() or not list(shared_generation_root().iterdir())


def test_half_built_generation_is_never_reused(home, fake_build):
    a, _ = home
    fingerprint = Venv(a).expected_stamp([])
    stale = shared_generation_root() / fingerprint
    (stale / ".lease-managed").parent.mkdir(parents=True)
    (stale / ".lease-managed").touch()  # a crashed builder's leftovers, no .published
    environment = Path(Venv(a).apply([])["environment"])
    assert environment == stale / "venv"
    assert len(fake_build["sync"]) == 1  # wiped and rebuilt, not leased as-is


def test_published_generation_failing_the_probe_is_rebuilt(home, fake_build):
    a, _ = home
    environment = Path(Venv(a).apply([])["environment"])
    generation = environment.parent
    (generation / "workspace" / ".fail-validate").touch()
    result = Venv(a).apply([])
    assert Path(result["environment"]) == environment  # same fingerprint, rebuilt in place
    assert len(fake_build["sync"]) == 2                # the second build replaced the broken bytes
    assert result.get("reused") is not True
    assert is_published(generation)


def test_probe_failure_under_selection_refuses_the_wipe(home, fake_build):
    """Review round 1, finding 3: a probe failure must not wipe what facts still select.

    Here no facts select anything, which is why the test above may rebuild in place. With a
    recorded selection the destructive arm is refused -- rebuilding under it would rewrite
    bytes another install chose -- and recovery is ``pm repair`` (which builds privately).
    """
    from pm.package import InstallError

    a, _ = home
    environment = Path(Venv(a).apply([])["environment"])
    generation = environment.parent
    runtime_facts_path(a).parent.mkdir(parents=True, exist_ok=True)
    runtime_facts_path(a).write_text(
        json.dumps({"packages": {"venv": {"environment": str(environment)}}}), encoding="utf-8")
    (generation / "workspace" / ".fail-validate").touch()
    with pytest.raises(InstallError, match="pm repair"):
        Venv(a).apply([])
    assert is_published(generation)      # bytes untouched: neither wiped nor rebuilt
    assert len(fake_build["sync"]) == 1


# ---------------------------------------------------------------- selection / repair

def test_recorded_pool_environment_selects(home, monkeypatch):
    monkeypatch.delenv("HERMES_SHARED_GENERATIONS", raising=False)  # reading a pool is never gated
    a, _ = home
    environment = shared_generation_root() / ("f" * 64) / "venv"
    environment.mkdir(parents=True)
    (environment / "pyvenv.cfg").write_text("version = 3.14\n", encoding="utf-8")
    runtime_facts_path(a).parent.mkdir(parents=True, exist_ok=True)
    runtime_facts_path(a).write_text(
        json.dumps({"packages": {"venv": {"environment": str(environment)}}}), encoding="utf-8")
    from pm.environments import selected_venv
    assert selected_venv(a) == environment.resolve()


def test_repair_of_a_shared_selection_builds_a_private_generation(home, fake_build):
    from pm.lock import SCHEMA
    a, _ = home
    result = Venv(a).apply([])
    environment = Path(result["environment"])
    resolved_lock = Path(result["resolved_lock"])
    runtime_facts_path(a).parent.mkdir(parents=True, exist_ok=True)
    runtime_facts_path(a).write_text(json.dumps({"schema": SCHEMA, "packages": {"venv": {
        "environment": str(environment), "resolved_lock": str(resolved_lock), "extras": []}}}),
        encoding="utf-8")
    repaired = Venv(a).apply([], repair=True)
    repaired_environment = Path(repaired["environment"])
    assert repaired_environment.is_relative_to(install_state_dir(a) / "environments")
    assert not repaired_environment.is_relative_to(shared_generation_root())
    assert is_published(environment.parent)  # the shared bytes are never rewritten by repair


# ---------------------------------------------------------------- leases / reclaim

def test_pool_generations_lease_outside_the_dependency_tree(home):
    generation = shared_generation_root() / ("f" * 64)
    generation.mkdir(parents=True)
    assert lease_dirs(generation)[0] == installs_root() / "leases" / "generations" / generation.name


def test_collect_keeps_leased_selected_and_young_and_collects_the_rest(home, monkeypatch):
    pool = shared_generation_root()
    fingerprint = "a" * 64

    def make(name, *, published=True, age_days=7, lease=0, selected_project=None):
        generation = pool / name
        (generation / "venv").mkdir(parents=True)
        (generation / "venv" / "pyvenv.cfg").write_text("version = 3.14\n", encoding="utf-8")
        marker = generation / ".lease-managed"
        marker.touch()
        if published:
            (generation / ".published").write_text(json.dumps({"fingerprint": name}), encoding="utf-8")
        import time
        old = time.time() - age_days * 86400
        os.utime(marker, (old, old))
        if lease:
            holder = _hold(installs_root() / "leases" / "generations" / name / "lease-1")
            monkeypatch.setitem(_KEEP, name, holder)
        if selected_project is not None:
            facts = install_state_dir(selected_project) / "facts.json"
            facts.parent.mkdir(parents=True, exist_ok=True)
            facts.write_text(json.dumps({"packages": {"venv": {"environment": str(generation / "venv")}}}),
                             encoding="utf-8")
        return generation

    _KEEP.clear()
    leased = make(fingerprint, lease=1)
    selected = make("b" * 64, selected_project=home[0])
    young = make("c" * 64, age_days=0)
    abandoned = make("d" * 64)
    half_built = pool / ("e" * 64)
    half_built.mkdir(parents=True)
    half_marker = half_built / ".lease-managed"
    half_marker.touch()
    import time
    old = time.time() - 7 * 86400
    os.utime(half_marker, (old, old))
    building = pool / ("f" * 64)
    building.mkdir(parents=True)
    (building / ".lease-managed").touch()
    os.utime(building / ".lease-managed", (old, old))
    holder = _hold(pool / "locks" / f"{'f' * 64}.lock")  # an in-flight build owns this lock
    try:
        removed = collect_shared_generations()
    finally:
        os.close(holder)
        for holder in _KEEP.values():
            os.close(holder)
        _KEEP.clear()
    assert removed == [abandoned, half_built]
    assert leased.is_dir() and selected.is_dir() and young.is_dir() and building.is_dir()


_KEEP: dict = {}


# ---------------------------------------------------------------- the hazard: who wins imports?

def test_calling_checkout_beats_another_checkouts_workspace_copy(tmp_path):
    """A real interpreter + a uv-shaped editable finder: the calling checkout must win sys.path.

    The pool generation's ``__editable__*`` finder maps project modules into the workspace copy
    of whichever checkout BUILT it. Activation puts the calling checkout first on sys.path, and
    the finder lands at the END of sys.meta_path (it installs itself from a .pth), so PathFinder
    must find the caller's modules first. This proves that on a real interpreter.
    """
    generation = tmp_path / "generation"
    checkout_b = tmp_path / "checkout-b"
    (generation / "workspace" / "demo_pkg").mkdir(parents=True)
    (generation / "workspace" / "demo_pkg" / "__init__.py").write_text('ORIGIN = "BUILDER"\n',
                                                                       encoding="utf-8")
    checkout_b.mkdir()
    (checkout_b / "demo_pkg").mkdir()
    (checkout_b / "demo_pkg" / "__init__.py").write_text('ORIGIN = "CALLER"\n', encoding="utf-8")

    venv = generation / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True,
                   capture_output=True, timeout=180)
    site = venv / "lib" / f"python{sys.version_info[0]}.{sys.version_info[1]}" / "site-packages"
    finder = site / "__editable___demo_pkg_finder.py"
    finder.write_text(f"""import importlib.abc, importlib.machinery, sys
MAPPING = {{'demo_pkg': {str(generation / 'workspace' / 'demo_pkg')!r}}}
class _EditableFinder:
    @staticmethod
    def find_spec(fullname, path=None, target=None):
        root = next((MAPPING[name] for name in sorted(MAPPING, key=len, reverse=True)
                     if fullname == name or fullname.startswith(name + '.')), None)
        if root is None:
            return None
        relative = fullname[len(next(n for n in MAPPING if fullname == n or fullname.startswith(n + '.'))):]
        location = str(root) + relative.replace('.', '/')
        location = location + '/__init__.py' if not relative else location + '.py'
        return importlib.machinery.ModuleSpec(fullname, importlib.machinery.SourceFileLoader(fullname, location))
def install():
    if not any(isinstance(f, _EditableFinder) for f in sys.meta_path):
        sys.meta_path.append(_EditableFinder)
""", encoding="utf-8")
    (site / "__editable__.demo_pkg.pth").write_text("import __editable___demo_pkg_finder; "
                                                    "__editable___demo_pkg_finder.install()\n",
                                                    encoding="utf-8")

    # Mirror what activate_dependencies does: checkout first, then the shared site-packages.
    script = (f"import sys; sys.path[:] = [{str(checkout_b)!r}, {str(site)!r}] + "
              "[p for p in sys.path if p]; import demo_pkg; print(demo_pkg.ORIGIN)")
    out = subprocess.run([str(venv / "bin" / "python"), "-c", script],
                         capture_output=True, text=True, cwd=checkout_b, timeout=120, check=False)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "CALLER"
