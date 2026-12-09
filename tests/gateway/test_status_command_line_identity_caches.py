"""The command-line identity matchers must not re-pay regex cost on every status poll.

The gateway-liveness walk re-validates the SAME multi-KB ``-c`` bootstrap command lines on
every poll (``/api/status`` topology collection, dashboard profile rows). The matcher is a
pure function of one string, and its bootstrap branch runs up to seven DOTALL fullmatches
per token span of the multi-KB source. Measured cost (t_bfb4e0b8, py-spy over a 2844 ms
/api/status): 9.4 s self-time in ``_bootstrap_entry`` per 60 s window — the single biggest
GIL hog on hermes-serve, starving the event loop so the desktop WS missed its heartbeat
(#106369 "gateway not connected" flaps).

Pinned here, the two halves of the fix:
  * the string-to-identity matchers cache their result per distinct command line (one
    regex pass, then dict hits — ``cache_info`` proves it), bounded so a busy /proc
    cannot grow them without limit; and
  * ``_bootstrap_entry`` short-circuits on a prefix test BEFORE any regex work for sources
    that cannot match any bootstrap shape (every bootstrap row is anchored and begins with
    a literal import line).
"""

from gateway import status as gw_status
from gateway import status_inline_source as sis


def _store_launcher_source(n_pad: int = 400) -> str:
    """The store-launcher shape (``hermes_cli._launchers.runtime_command``): anchored
    ``import os, sys, runpy;`` … ``runpy.run_module('hermes_cli.main', …)``, padded to the
    multi-KB size the real launcher carries."""
    pad = ";".join(f"_env_{i} = os.environ.get('HERMES_{i}')" for i in range(n_pad))
    return (
        "import os, sys, runpy;" + pad + ";"
        "runpy.run_module('hermes_cli.main', run_name='__main__', alter_sys=True)"
    )


def _clear_caches():
    gw_status._gateway_command_subcommand.cache_clear()
    gw_status.profile_flag_value.cache_clear()


class _SpyPattern:
    """Wraps a compiled bootstrap pattern to count ``fullmatch`` calls."""

    def __init__(self, inner):
        self.inner = inner
        self.calls = 0

    def fullmatch(self, s):
        self.calls += 1
        return self.inner.fullmatch(s)


def test_gateway_command_subcommand_is_cached_per_command_line():
    """A repeat poll of the same gateway command line costs a dict hit, not a regex storm."""
    cmd = f"/usr/bin/python3 -I -c {_store_launcher_source()} gateway run"
    _clear_caches()
    first = gw_status._gateway_command_subcommand(cmd)
    second = gw_status._gateway_command_subcommand(cmd)
    assert first == second == "run"
    info = gw_status._gateway_command_subcommand.cache_info()
    assert info.misses == 1 and info.hits == 1
    # Distinct command lines are distinct keys — the cache never fuses two processes.
    assert gw_status._gateway_command_subcommand(
        f"/usr/bin/python3 -I -c {_store_launcher_source()} gateway restart") == "restart"
    assert gw_status._gateway_command_subcommand.cache_info().misses == 2


def test_profile_flag_value_is_cached_per_command_line():
    """``profile_flag_value`` runs the same bootstrap scan on every liveness record; a
    repeat poll must be a dict hit (it is pure string logic, same contract)."""
    cmd = f"/usr/bin/python3 -I -c {_store_launcher_source()} gateway run"
    _clear_caches()
    assert gw_status.profile_flag_value(cmd) is None
    gw_status.profile_flag_value(cmd)
    info = gw_status.profile_flag_value.cache_info()
    assert info.misses == 1 and info.hits == 1
    assert gw_status.profile_flag_value("hermes -p ops gateway run") == "ops"


def test_identity_caches_are_bounded():
    """/proc holds processes any local user spawned; the caches must be bounded LRUs, not
    dicts that grow with the number of distinct command lines seen."""
    _clear_caches()
    for i in range(2000):
        gw_status._gateway_command_subcommand(f"python3 /tmp/script_{i}.py")
    assert gw_status._gateway_command_subcommand.cache_info().currsize <= 1024


def test_bootstrap_entry_skips_regex_for_non_bootstrap_sources(monkeypatch):
    """A multi-KB inline program that cannot be any bootstrap shape (the restart watcher,
    venv probes, pip one-liners — the bulk of ``-c`` processes) must reach ZERO compiled
    ``fullmatch`` calls. Before the prefix guard each was one O(n^2) regex storm per poll."""
    spies = [_SpyPattern(p) for p in sis._BOOTSTRAPS]
    monkeypatch.setattr(sis, "_BOOTSTRAPS", tuple(spies))
    big = "import os, subprocess, sys, time\n" + ("x = 'y'\n" * 3000)
    assert sis._bootstrap_entry(big, []) is None
    assert sum(s.calls for s in spies) == 0


def test_bootstrap_entry_still_recognizes_bootstrap_shapes():
    """The guard must not reject any real shape: the store launcher still resolves with
    zero argv."""
    assert sis._bootstrap_entry(_store_launcher_source(50), []) == ["-m", "hermes_cli.main"]


def test_liveness_matcher_recosts_repeats(tmp_path, monkeypatch):
    """The card criterion at function level: ``_record_matches_live_gateway_pid`` on the
    same stable gateway command line twice (two polls) must hit the cache the second time,
    so no poll after the first pays full-source regex for an unchanged process."""
    cmd = f"/usr/bin/python3 -I -c {_store_launcher_source(50)} gateway run"
    home = tmp_path / "profiles" / "ops"
    home.mkdir(parents=True)
    monkeypatch.setattr(gw_status, "_read_process_cmdline", lambda pid: cmd)
    monkeypatch.setattr(gw_status, "_host_gateway_serves_home", lambda pid, h: True)
    _clear_caches()
    first = gw_status._record_matches_live_gateway_pid({}, 4242, expected_home=home)
    hits_after_first = gw_status._gateway_command_subcommand.cache_info().hits
    second = gw_status._record_matches_live_gateway_pid({}, 4242, expected_home=home)
    assert first is True and second is True
    assert gw_status._gateway_command_subcommand.cache_info().hits > hits_after_first
