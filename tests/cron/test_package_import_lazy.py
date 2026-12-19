"""``import cron`` must not boot the whole scheduler (t_3adfb2f2).

``cron/__init__.py`` eagerly imported ``cron.jobs`` (3.4k lines) and ``cron.scheduler``
(4.5k lines, plus the agent/hermes_cli tree behind it) so ``from cron import tick`` kept
working at any importer. Every importer paid that cost — including the restart-safe worker,
whose per-fire boot CPU is what t_3adfb2f2 is about. The package attributes stay reachable
(PEP 562 ``__getattr__``); they just stop being imported until someone asks.

The worker package-init side effect (PM dependency boot while the worker marker is set)
must stay eager and FIRST — #122222/#122290: the package's first third-party import needs
the committed generation already leased.
"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

from tests.fixtures.child_env import hermes_child_env

REPO = Path(__file__).resolve().parents[2]


def _run_probe(code: str, env_extra: dict[str, str] | None = None,
               tmp_home: Path | None = None) -> dict:
    import tempfile
    env = hermes_child_env(
        lambda k: not k.startswith(("_HERMES_", "HERMES_")) and not k.endswith(("_API_KEY", "_TOKEN")),
    )
    env["HERMES_HOME"] = str(tmp_home if tmp_home is not None else tempfile.mkdtemp(prefix="cron-lazy-"))
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True, text=True, timeout=180, cwd=str(REPO), env=env, check=False,
    )
    assert proc.returncode == 0, f"probe failed: {proc.stderr[-2000:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_bare_import_cron_pulls_neither_jobs_nor_scheduler(tmp_path):
    out = _run_probe("""
        import json, sys
        import cron
        print(json.dumps({
            "jobs": "cron.jobs" in sys.modules,
            "scheduler": "cron.scheduler" in sys.modules,
        }))
    """)
    assert out == {"jobs": False, "scheduler": False}, (
        "cron package init must defer cron.jobs/cron.scheduler until first attribute use"
    )


def test_public_package_api_still_resolves_lazily():
    out = _run_probe("""
        import json
        import cron
        names = ["create_job", "get_job", "list_jobs", "remove_job", "update_job",
                 "pause_job", "resume_job", "trigger_job", "rearm_oneshot", "JOBS_FILE", "tick"]
        values = {name: type(getattr(cron, name)).__name__ for name in names}
        import sys
        print(json.dumps({"values": values,
                          "scheduler_loaded": "cron.scheduler" in sys.modules,
                          "jobs_loaded": "cron.jobs" in sys.modules}))
    """)
    assert all(v in ("function", "str", "PosixPath", "WindowsPath") for v in out["values"].values()), out
    assert out["jobs_loaded"] and out["scheduler_loaded"]


def test_from_import_and_submodule_attribute_access_still_work():
    out = _run_probe("""
        import json
        from cron import tick
        import cron
        print(json.dumps({"tick": callable(tick), "sched": cron.scheduler is not None}))
    """)
    assert out == {"tick": True, "sched": True}


def test_unknown_attribute_raises_attribute_error():
    out = _run_probe("""
        import json
        import cron
        try:
            cron.definitely_not_a_cron_name
            print(json.dumps({"raised": False}))
        except AttributeError:
            print(json.dumps({"raised": True}))
    """)
    assert out == {"raised": True}


def test_worker_package_init_still_boots_dependencies_before_anything_else():
    """The marker-gated PM boot stays eager in package init: a bare ``import cron`` under
    the worker marker must activate dependencies BEFORE cron.jobs is imported — and with
    the lazy init, cron.jobs must not be imported at all by that point."""
    out = _run_probe("""
        import json, sys
        calls = []
        import pm.environments as pmenv
        _real = pmenv.activate_dependencies
        def fake(root):
            calls.append(("cron.jobs" in sys.modules))
            return False
        pmenv.activate_dependencies = fake
        import cron
        print(json.dumps({"calls": calls, "jobs_loaded": "cron.jobs" in sys.modules}))
    """, {"_HERMES_CRON_WORKER_BOOT": "1"})
    assert out["calls"] == [False], f"PM boot did not run (or ran late): {out}"
    assert out["jobs_loaded"] is False
