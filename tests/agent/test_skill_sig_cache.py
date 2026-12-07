"""Bounded-staleness skills signature cache (t_4cab1969).

The change watcher signed every published scope every 2s and every inbound lookup re-signed its
own scope, each pass re-resolving roots and re-walking every skills tree; a scope-saturated
gateway under I/O pressure sustained a core re-statting ~10,990 skill files back-to-back. The fix
is a bounded-TTL signature cache with cheap invalidation (the profile_roster_cache pattern,
PR #114). These tests pin BOTH halves of the contract: steady state collapses to one pass per
floor, and skill create/delete is still picked up within the stated staleness bound.

tests/conftest.py zeroes HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS for every test; each test here
sets the knob explicitly. The clock is faked through ``sc._sig_now`` so floors and storm
intervals are tested without sleeping.
"""

import time

import pytest


def _make_skill(skills_dir, name):
    skill_dir = skills_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Description for {name}.\n---\n\nDo the thing.\n",
        encoding="utf-8",
    )
    return skill_dir


@pytest.fixture
def sig_env(tmp_path, monkeypatch):
    """A patched skills tree, a fake clock, and a walk counter on the stat pass itself."""
    import agent.skill_commands as sc
    import tools.skills_tool as st

    skills = tmp_path / "skills"
    skills.mkdir()
    monkeypatch.setattr(st, "SKILLS_DIR", skills)
    monkeypatch.setattr(sc, "_skill_commands_by_key", {})
    monkeypatch.setattr(sc, "_skill_commands_sig_by_key", {})

    fake = {"t": 1000.0}
    monkeypatch.setattr(sc, "_sig_now", lambda: fake["t"])

    calls = {"walks": 0}
    real_scan = st._skills_scan_signature

    def counting(dirs_to_scan, disabled):
        calls["walks"] += 1
        return real_scan(dirs_to_scan, disabled)

    monkeypatch.setattr(st, "_skills_scan_signature", counting)
    sc.invalidate_skill_sig_cache()
    sc._sig_last_pass_cost = 0.0
    return {
        "sc": sc,
        "st": st,
        "skills": skills,
        "fake": fake,
        "calls": calls,
        "monkeypatch": monkeypatch,
    }


def test_steady_state_signs_the_tree_once_per_floor(sig_env):
    """No pass loop when nothing changes: 50 watcher calls, one walk per floor."""
    env = sig_env
    env["monkeypatch"].setenv("HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS", "30")
    _make_skill(env["skills"], "steady")

    first = env["sc"].published_scopes_signature()
    for _ in range(50):
        assert env["sc"].published_scopes_signature() == first
    assert env["calls"]["walks"] == 1

    env["fake"]["t"] += 29.0
    assert env["sc"].published_scopes_signature() == first
    assert env["calls"]["walks"] == 1  # inside the floor: still served

    env["fake"]["t"] += 2.0  # past 30s: exactly one recompute, nothing more
    env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 2


def test_kill_switch_zero_walks_every_call(sig_env):
    env = sig_env
    env["monkeypatch"].setenv("HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS", "0")
    _make_skill(env["skills"], "legacy")
    for _ in range(5):
        env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 5


def test_create_and_delete_picked_up_within_the_stated_bound(sig_env):
    """A silent external create/delete moves the signature after one floor — not before, not later."""
    env = sig_env
    env["monkeypatch"].setenv("HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS", "30")
    _make_skill(env["skills"], "first")
    base = env["sc"].published_scopes_signature()

    _make_skill(env["skills"], "installed-elsewhere")
    assert (
        env["sc"].published_scopes_signature() == base
    )  # bound: masked while the floor holds

    env["fake"]["t"] += 31.0
    after_create = env["sc"].published_scopes_signature()
    assert after_create != base  # create picked up within one floor

    import shutil

    shutil.rmtree(env["skills"] / "installed-elsewhere")
    env["fake"]["t"] += 31.0
    assert (
        env["sc"].published_scopes_signature() != after_create
    )  # delete picked up within one floor


def test_invalidation_overrides_the_floor(sig_env):
    """Own-process writes / explicit reloads are immediate, not floor-bounded (profile_roster precedent)."""
    env = sig_env
    env["monkeypatch"].setenv("HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS", "300")
    _make_skill(env["skills"], "seed")
    env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 1

    _make_skill(env["skills"], "own-write")
    env["sc"].invalidate_skill_sig_cache()
    env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 2  # no waiting out 300s


def test_clear_skills_cache_reaches_the_sig_cache(sig_env):
    """The reload seam (reload_skills -> clear_skills_cache) must not wait out the sig floor either."""
    env = sig_env
    env["monkeypatch"].setenv("HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS", "300")
    _make_skill(env["skills"], "seed")
    env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 1
    env["st"].clear_skills_cache()
    env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 2


def test_storm_floor_stops_the_pass_loop(sig_env):
    """The Dec-5 regime: a 27s pass against a 2s watcher interval. A fixed 30s floor alone would
    keep re-running back-to-back (pass finishes past its deadline); the cost-aware floor
    (max(floor, 3x pass duration)) makes the watcher yield instead."""
    env = sig_env
    env["monkeypatch"].setenv("HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS", "30")
    _make_skill(env["skills"], "storm")
    real_scan = env["st"]._skills_scan_signature
    slow_calls = {"n": 0}

    def slow(dirs_to_scan, disabled):
        slow_calls["n"] += 1
        env["fake"]["t"] += 27.0  # the walk itself burns 27s of box time
        return real_scan(dirs_to_scan, disabled)

    env["monkeypatch"].setattr(env["st"], "_skills_scan_signature", slow)
    env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 1
    assert env["sc"]._skills_sig_interval() == pytest.approx(81.0)  # 3 x the 27s pass

    # A whole 27s pass-duration of box time later — the old loop point — no second walk.
    env["fake"]["t"] += 27.0
    env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 1

    env["fake"]["t"] += 28.0  # past 3x27 from the pass start
    env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 2


def test_new_watched_scope_bypasses_the_pass_cache(sig_env):
    """A session publishing a new scope changes the watched set: immediate recompute inside the floor."""
    env = sig_env
    env["monkeypatch"].setenv("HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS", "300")
    _make_skill(env["skills"], "seed")
    env["sc"].published_scopes_signature()
    assert env["calls"]["walks"] == 1
    with env["sc"]._publish_lock:
        env["sc"]._skill_commands_by_key[("telegram", "/home/other", None)] = {}
    env["sc"].published_scopes_signature()
    # Second pass = ambient walk + the newly watched scope's walk: the recompute was NOT masked.
    assert env["calls"]["walks"] == 3


def test_lookup_probe_is_cached_and_scan_refill_prevents_retrigger(sig_env):
    """get_skill_commands probes the tree on every inbound message. With the floor active: cold
    lookup scans, the warm lookup serves the published map without a walk, and the rescan after a
    real external create does not retrigger on the following lookup."""
    env = sig_env
    env["monkeypatch"].setenv("HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS", "30")
    import agent.skill_commands as sc
    import tools.skills_tool as st

    _make_skill(env["skills"], "first")
    walks_after_cold = None
    st.clear_skills_cache()
    cmds = sc.get_skill_commands()
    assert "/first" in cmds
    walks_after_cold = env["calls"]["walks"]

    env["fake"]["t"] += 1.0  # same floor
    assert sc.get_skill_commands() is cmds
    assert env["calls"]["walks"] == walks_after_cold  # no walk per inbound message

    _make_skill(env["skills"], "installed-elsewhere")
    assert (
        "/installed-elsewhere" not in sc.get_skill_commands()
    )  # masked within the bound
    env["fake"]["t"] += 31.0
    cmds2 = sc.get_skill_commands()
    assert "/installed-elsewhere" in cmds2  # picked up within one floor
    walks_after_rescan = env["calls"]["walks"]
    env["fake"]["t"] += 1.0
    assert sc.get_skill_commands() is cmds2
    assert env["calls"]["walks"] == walks_after_rescan  # scan refilled: no rescan storm


def test_unreadable_root_is_never_served(sig_env):
    """A None signature (OSError) must not be cached for a floor — the next call retries."""
    env = sig_env
    env["monkeypatch"].setenv("HERMES_SKILLS_SIG_MIN_RECOMPUTE_SECONDS", "300")

    def boom(d, x):
        env["calls"]["walks"] += 1
        raise PermissionError("denied")

    env["monkeypatch"].setattr(env["st"], "_skills_scan_signature", boom)
    assert env["sc"]._skill_dirs_signature_probe(("p", "h", None)) is None
    assert (
        env["sc"]._skill_dirs_signature_probe(("p", "h", None)) is None
    )  # recomputed, not cached
    assert env["calls"]["walks"] == 2


def test_cache_is_bounded(sig_env):
    env = sig_env
    for i in range(env["sc"]._SIG_CACHE_MAX_SCOPES + 300):
        env["sc"]._skill_sig_cache_store(
            ("plat", f"/home/{i}", None), (("row", i, ()),), 1.0
        )
    assert len(env["sc"]._sig_scoped) <= env["sc"]._SIG_CACHE_MAX_SCOPES
