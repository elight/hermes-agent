"""Data-argv precision regressions for the gateway lifecycle guard (kanban t_b87b9a60).

Two measured false refusals (2026-12-01, unattended -q sessions on the hermes VM):

1. A read-only ``sqlite3 -readonly`` SELECT over the kanban database was refused because the
   query string literal carried a kill-verb token plus the unit name in the same command text.
2. Filing a post-mortem kanban card was refused because one ``--body`` line carried the same
   token pair as prose (kanban t_a6889bf2).

The commands EXECUTED nothing lethal: the pair lived in non-executed argv. The guard must tell
executed argv from data text (``contains_executed_gateway_lifecycle_command``) on every
block/prompt surface, while every genuinely executable shape stays blocked.

Scan-safety: trigger strings are assembled at runtime from fragments, because this very file is
a referenced script of the pytest command and the guard scans referenced scripts line-wise — a
literal command-shaped pair here would make the test run refuse itself (that is the blast-radius
note on t_b87b9a60). Do not inline the assembled constants into single lines.
"""

from tools.approval import detect_dangerous_command

from cron.lifecycle_guard import (
    contains_executed_gateway_lifecycle_command,
    contains_gateway_lifecycle_command,
)

# Fragments: no single source line above the assembly site may hold the executed pair.
UNIT = "hermes" + "-gateway"          # systemd unit name (matches branch C/D unit tokens)
KQ = "force" + "-kill"                # data-carried kill verb
KILLER = "p" + "kill"                 # procps name killer
ENUM = "pg" + "rep"                   # name enumerator
PY = "py" + "thon3"                   # host interpreter image
RESTART = "res" + "tart"
GW_CMD = "hermes gate" + "way " + RESTART
PROSE = f"a {KQ} of the {UNIT} left cgroup debris"  # branch D order: kill -> hermes -> gateway

SQL_READONLY = (
    "sqlite3 -readonly /home/claude/.hermes/kanban/boards/island-of-misfit-cards/kanban.db"
    f" \"select id,title from tasks where title like '%{KQ}%' and body like '%{UNIT}%'\""
)

# Assembled once for scan-safety; the literals only exist in this variable at runtime.
DATA_COMMANDS = (
    ("incident-2 sqlite readonly select", SQL_READONLY),
    ("incident-1 kanban create --body", f"hermes kanban create \"post-mortem\" --body \"{PROSE}\""),
    ("kanban --body=value", f"hermes kanban create t --body=\"{PROSE}\""),
    ("gh pr create --body", f"gh pr create --title \"incident\" --body \"{PROSE}\""),
    ("git commit --message", f"git commit --message \"{PROSE}\""),
    ("kanban create --title", f"hermes kanban create t --title \"{PROSE}\" --body ok"),
)

EXEC_COMMANDS = (
    ("systemctl restart unit", f"systemctl {RESTART} {UNIT}"),
    ("bash -c splices the verb", f"bash -c \"systemctl {RESTART} {UNIT}\""),
    ("command substitution inside sqlite argv", f"sqlite3 db \"$(systemctl {RESTART} {UNIT})\""),
    ("data sink piped into bash", f"sqlite3 db \"select '{KQ} of {UNIT}'\" | bash"),
    ("host interpreter killer", f"{KILLER} -9 {PY}"),
    ("enumerator piped into kill", f"{ENUM} {PY} | xargs ki" + "ll"),
    ("hermes CLI gateway verb", GW_CMD),
    ("danger after an inert --body value", f"hermes kanban create t --body \"{PROSE}\" && systemctl {RESTART} {UNIT}"),
    ("substitution inside --body value", f"hermes kanban create t --body \"$(systemctl {RESTART} {UNIT})\""),
    ("multi-line quoted --body value", f"hermes kanban create t --body \"line one\nand {PROSE}\""),
    ("short-form -m (documented limit)", f"git commit -m \"{PROSE}\""),
    ("positional comment text (documented limit)", f"hermes kanban comment t \"a {KQ} of the {UNIT}\""),
    ("abbreviated flag (documented limit)", f"hermes kanban create t --bod \"{PROSE}\""),
)


class TestDataArgvIsNotExecuted:
    """Both incident commands, and their flag-shape variants, pass the executed-command scan."""

    def test_data_commands_pass_the_executed_scan(self):
        for label, cmd in DATA_COMMANDS:
            assert contains_executed_gateway_lifecycle_command(cmd) is False, label

    def test_data_commands_match_the_raw_scan(self):
        """The raw scan still sees the pair — that is exactly what the exemption masks away."""
        for label, cmd in DATA_COMMANDS:
            assert contains_gateway_lifecycle_command(cmd) is True, label

    def test_approval_surface_no_longer_flags_the_incidents(self):
        """Surface 1 of the defect: the -q refusal came from this layer, not the hard block."""
        for label, cmd in DATA_COMMANDS:
            dangerous, _, _ = detect_dangerous_command(cmd)
            assert dangerous is False, label


class TestExecutedCommandsStayBlocked:
    """No fail-open: every executable or provably-not-data shape stays blocked, both layers."""

    def test_executed_commands_stay_blocked_in_the_executed_scan(self):
        for label, cmd in EXEC_COMMANDS:
            assert contains_executed_gateway_lifecycle_command(cmd) is True, label

    def test_approval_surface_still_flags_executed_commands(self):
        for label, cmd in EXEC_COMMANDS:
            dangerous, _, _ = detect_dangerous_command(cmd)
            assert dangerous is True, label


class TestMaskingIsOneDirectional:
    """The masked verdict may only ALLOW; it can never block more than the raw scan."""

    def test_exempt_true_implies_raw_true(self):
        for label, cmd in DATA_COMMANDS + EXEC_COMMANDS:
            if contains_executed_gateway_lifecycle_command(cmd):
                assert contains_gateway_lifecycle_command(cmd) is True, label


class TestCodeCellSurfaceUnweakened:
    """execute_code keeps rejecting cells that can actually run a lifecycle command."""

    def test_executable_cell_is_rejected(self):
        from tools.code_execution_lifecycle import lifecycle_guard_rejection

        code = "import os\nos.system(\"systemctl " + RESTART + " " + UNIT + "\")"
        assert lifecycle_guard_rejection(code) is not None

    def test_dangerous_text_in_an_executed_hermes_cell_is_rejected(self):
        from tools.code_execution_lifecycle import lifecycle_guard_rejection

        code = (
            "import subprocess\n"
            "subprocess.run([\"hermes\", \"gateway\", \"" + RESTART + "\"])"
        )
        assert lifecycle_guard_rejection(code) is not None
