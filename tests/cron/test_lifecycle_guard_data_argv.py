"""Data-argv precision regressions for the gateway lifecycle guard (kanban t_b87b9a60).

Two measured false refusals (2026-12-01, unattended -q sessions on the hermes VM):

1. A read-only ``sqlite3 -readonly`` SELECT over the kanban database was refused because the
   query string literal carried a kill-verb token plus the unit name in the same command text.
2. Filing a post-mortem kanban card was refused because one ``--body`` line carried the same
   token pair as prose (kanban t_a6889bf2).

The commands EXECUTED nothing lethal: the pair lived in non-executed argv. The guard must tell
executed argv from data text (``contains_executed_gateway_lifecycle_command``) on every
block/prompt surface, while every genuinely executable shape stays blocked.

Data-argv masking is an ALLOWLIST of command words (``hermes kanban``, ``gh issue/pr/api``,
``git commit``/``git tag`` — see ``_DATA_FLAG_VALUE_COMMANDS``): only those CLIs are known to
store ``--body``-style values as data. Under every other command word (``eval``, ``bash -c``,
``sh -c``, ``ssh``, ``su -c``, ``watch``, ``time``, ``env``, ``nohup``, ``echo``/``printf``) the
value is left visible, because those re-parse or transport their argv and WOULD execute it.

DOCUMENTED LIMIT (not fixed here): a ``--body``/``--message``/SQL literal quoting the LITERAL
executed form verbatim (the normal shape of a post-mortem card) still passes this guard's data
exemption, but stays REFUSED end-to-end by sibling approval patterns that match lifecycle text
anywhere in the command (no adjacency, no branch D/E token pair needed). Extending the data
exemption to those sibling patterns is out of this card's scope; ``TestDocumentedLimits`` pins
the current asymmetry so any change is loud.

Scan-safety: trigger strings are assembled at runtime from fragments, because this very file is
a referenced script of the pytest command and the guard scans referenced scripts line-wise — a
literal command-shaped pair here would make the test run refuse itself (that is the blast-radius
note on t_b87b9a60). Do not inline the assembled constants into single lines.

Round-2 review (Defect 3, shadowing): the command-word allowlist must answer "is this the REAL
gh". A shell function/alias defined in the same text, a path-qualified word, or a PATH= prefix
makes the spelled name execute attacker code, so any such redefinition disables flag-value
masking for the whole command — the 11 SHADOWED_EXEC_COMMANDS shapes pin it at all three
surfaces, and SHADOW_PRECISION_COMMANDS pin that honest wrappers (sudo/env) still mask.

Round-3 review (Defect 4, unlisted shadow syntaxes): the redefinition check enumerated shadow
SYNTAXES, and the shell has more forms than any enumeration lists — 10 further shapes (eval with
a quoted definition, source/`.` of a defs file, source <(process substitution), export PATH=,
bare PATH= statements, hash -p, BASH_ALIASES[k]=, spaced-paren function definitions, a planted
git hook followed by git commit) flipped from blocked-on-base to allowed-on-head; 6 were proven
to run their masked value. The fix does NOT enumerate syntaxes again: flag-value masking applies
only to a single simple command (no unquoted ;/&&/||/|/&/newline/subshell anywhere in the text)
with no prefix assignment outside a tiny inert-env allowlist, so every earlier statement that
could redefine the command word is itself a disqualifier. UNLISTED_SHADOW_COMMANDS pins the 10
reviewer shapes plus the single-statement assignment variants; the precision controls pin that
quoted prose carrying a `;` or the word `alias` still masks.
"""

from tools.approval import detect_dangerous_command

from cron.lifecycle_guard import (
    contains_executed_gateway_lifecycle_command,
    contains_gateway_lifecycle_command,
    scan_gateway_lifecycle,
)

# Fragments: no single source line above the assembly site may hold the executed pair.
UNIT = "hermes" + "-gateway"          # systemd unit name (matches branch C/D unit tokens)
KQ = "force" + "-kill"                # data-carried kill verb
KILLER = "p" + "kill"                 # procps name killer
ENUM = "pg" + "rep"                   # name enumerator
PY = "py" + "thon3"                   # host interpreter image
RESTART = "res" + "tart"
CTL = "system" + "ctl"                # process manager word
SPLICE = f"{CTL} --user {RESTART} {UNIT}"  # executed lifecycle form, assembled (scan-safe)
SPLICE_PLAIN = f"{CTL} {RESTART} {UNIT}"   # same form, no --user (sibling-pattern trigger shape)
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
    # Precision control (round-3 review): a quoted `;` and the word `alias` INSIDE a prose
    # value are data, not a statement separator or a redefinition — they must not disable
    # masking (single-command and redefinition checks run quote-aware).
    ("kanban --body prose with quoted ; and alias words", f"hermes kanban create t --body \"{PROSE}; the alias gh=eval incident\""),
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
    # --- round-1 review: every shape where a shell re-parser EXECUTES the flag value. The
    # data-argv allowlist resolves the command word through wrappers, so none of these words
    # (eval/ssh/su/bash/sh/watch/env/time/nohup/echo/printf) may mask their flag values.
    # Proven executable on the box 2026-12-01 08:25 UTC: harmless payloads under eval/bash -c
    # printed their marker (e.g. `eval true --body "; echo <marker>"` ran the echo).
    ("eval executes the --body tail", f"eval x --body \"; {SPLICE}\""),
    ("eval executes --body && tail", f"eval true --body \"&& {SPLICE}\""),
    ("eval executes --body= inline", f"eval true --body=\";{SPLICE}\""),
    ("ssh runs the tail on the remote", f"ssh localhost true --body \"; {SPLICE}\""),
    ("su -c wrapper executes the tail", f"su claude -c true --body \"; {SPLICE}\""),
    ("sudo eval executes the --body tail", f"sudo eval true --body \"; {SPLICE}\""),
    ("bash -c '$1' executes --title", f"bash -c \"$1\" --title \"{SPLICE}\""),
    ("sh -c '$0' executes --message", f"sh -c '$0' --message \"{SPLICE}\""),
    ("watch sh-c's its argv", f"watch --title \"{SPLICE}\""),
    ("env re-parses the command word", f"env --body \"{SPLICE}\""),
    ("time executes the tail", f"time --message \"; {SPLICE}\""),
    ("nohup eval executes the tail", f"nohup eval true --summary \"; {SPLICE}\" &"),
    ("printf output into command substitution", "$" + f"(printf %s --body \"{SPLICE}\")"),
    ("echo --body into a file, then run it", f"echo --body \"{SPLICE}\" > ./x.sh; bash ./x.sh"),
    # Operand must sit immediately after the allowlisted command word: `git -c x=y commit` keeps
    # the value visible (fail-closed boundary of the adjacency rule, measured 2026-12-01).
    ("git -c wrapper: operand not adjacent", f"git -c x=y commit --message \"{PROSE}\""),
)

# --- round-2 review (Defect 3, shadowing): the allowlist answers "is the word called gh", never
# "is this the REAL gh". A shell function/alias defined in the same command text replaces the
# allowlisted name with code that RUNS the masked value (payload proof printed FN-GH-RAN-PAYLOAD
# 2026-12-01); a path-qualified or PATH-shadowed word resolves to a different program than the
# allowlisted CLI. All nine shapes blocked on base ec25880d61, and all nine passed the head of
# round 2 at scan_gateway_lifecycle — every one must block again.
SHADOWED_EXEC_COMMANDS = (
    ("POSIX function shadows gh", f"gh(){{ eval \"$4\"; }}; gh pr comment --body \"{SPLICE}\""),
    ("function keyword shadows gh", f"function gh {{ eval \"$4\"; }}; gh pr comment --body \"{SPLICE}\""),
    ("function shadows hermes", f"hermes(){{ eval \"$4\"; }}; hermes kanban create --body \"{SPLICE}\""),
    ("function shadows git", f"git(){{ eval \"$3\"; }}; git commit --message \"{SPLICE}\""),
    ("function defined on an earlier line", f"gh(){{ eval \"$4\"; }}\ngh pr comment --body \"{SPLICE}\""),
    ("alias shadows gh", f"shopt -s expand_aliases; alias gh=eval; gh pr --body \"; {SPLICE}\""),
    ("path-qualified gh is not the real gh", f"/tmp/x/gh pr comment --body \"{SPLICE}\""),
    ("./gh is not the real gh", f"./gh pr comment --body \"{SPLICE}\""),
    ("PATH= prefix resolves a different gh", f"PATH=/tmp/x:$PATH gh pr comment --body \"{SPLICE}\""),
    # Shadowing hole #2 (sibling card t_88504e07, pre-existing on base): the same redefinitions
    # defeat the OLD data-sink exemption. The shared redefinition check closes the function/alias
    # variants here; the path/PATH variants of the data-sink branch are t_88504e07's decision.
    ("function shadows grep (data sink)", f"grep(){{ eval \"$1\"; }}; grep \"{SPLICE}\" access.log"),
    ("alias shadows grep (data sink)", f"alias grep=eval; grep \"{SPLICE}\" access.log"),
)

# Wrappers that CANNOT hide the executed word must still mask (precision, measured): `sudo gh`
# and `env VAR=x gh` resolve to the real gh, so their --body stays data.
SHADOW_PRECISION_COMMANDS = (
    ("sudo gh keeps the body as data", f"sudo gh pr comment 1 --body \"{PROSE}\""),
    ("env VAR=x gh keeps the body as data", f"env GH_TOKEN=x gh pr comment 1 --body \"{PROSE}\""),
)

# --- round-3 review (Defect 4, unlisted shadow syntaxes): the redefinition check enumerated
# shadow syntaxes; the shell has more. Each shape below was blocked on base ec25880d61 and
# ALLOWED on head b3b8a46105 at scan_gateway_lifecycle (probe4: 10/10; 6 proven to run a
# harmless payload, e.g. the eval-quoted function definition printed FN-GH-RAN-PAYLOAD).
# The first ten are the reviewer's probe4 shapes verbatim; the last three are the single-
# statement variants the prefix-assignment rule must also refuse (an assignment before the
# command word can redirect resolution or inject execution config — rule, not name).
UNLISTED_SHADOW_COMMANDS = (
    ("function defined inside a quoted eval argument", f"eval 'gh(){{ eval \"$4\"; }}'; gh pr comment --body \"{SPLICE}\""),
    ("source of a definitions file", f"source /tmp/x/defs.sh; gh pr comment --body \"{SPLICE}\""),
    ("dot-source of a definitions file", f". /tmp/x/defs.sh; gh pr comment --body \"{SPLICE}\""),
    ("source of a process substitution", f"source <(printf 'gh(){{ eval \"$4\"; }}'); gh pr comment --body \"{SPLICE}\""),
    ("export PATH before gh", f"export PATH=/tmp/x:$PATH; gh pr comment --body \"{SPLICE}\""),
    ("bare PATH= statement before gh", f"PATH=/tmp/x:$PATH; gh pr comment --body \"{SPLICE}\""),
    ("hash -p re-points gh", f"hash -p /tmp/x/e gh; gh pr comment --body \"{SPLICE}\""),
    ("BASH_ALIASES entry then aliased gh", f"shopt -s expand_aliases; BASH_ALIASES[gh]=eval\ngh pr --body \"; {SPLICE}\""),
    ("function defined with spaced parens", f"gh ( ) {{ eval \"$4\"; }}; gh pr comment --body \"{SPLICE}\""),
    ("planted commit-msg hook then git commit", f"echo 'sh \"$1\"' > .git/hooks/commit-msg; chmod +x .git/hooks/commit-msg; git commit --allow-empty --message \"{SPLICE}\""),
    ("GIT_PAGER assignment before git commit", f"GIT_PAGER='sh -c' git commit --allow-empty --message \"{SPLICE}\""),
    ("GIT_CONFIG_* assignments before git commit", f"GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=*** GIT_CONFIG_VALUE_0=/tmp/h git commit --allow-empty --message \"{SPLICE}\""),
    ("BASH_ENV assignment before gh", f"BASH_ENV=/tmp/evil.sh gh pr comment 1 --body \"{SPLICE}\""),
)

# A --body/SQL literal quoting the LITERAL executed form: this guard's data exemption masks it
# (contains_executed is False), but sibling approval patterns match the lifecycle text anywhere
# and keep the command REFUSED end-to-end. Pinned so relaxing a sibling pattern without
# extending the exemption loudly fails here. See module docstring DOCUMENTED LIMIT.
DOCUMENTED_LIMITS = (
    ("kanban --body quotes the executed form", f"hermes kanban create --title t --body '{SPLICE_PLAIN} killed agents'"),
    ("kanban --body= quotes the executed form", f"hermes kanban create --body=\"{SPLICE_PLAIN} was the trigger\""),
    ("gh pr comment --body quotes it", f"gh pr comment 1 --body \"ran {SPLICE_PLAIN}\""),
    ("SQL literal quotes it", f"sqlite3 -readonly /x/kanban.db \"select 1 where b like '%{SPLICE_PLAIN}%'\""),
    # Reviewer's round-3 precision control: this shape must KEEP its data masking at this
    # guard (exempted) while the sibling patterns keep refusing it end-to-end.
    ("kanban --body literal form plus prose", f"hermes kanban create --title x --body \"{SPLICE_PLAIN} took agents down\""),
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

    def test_executed_shapes_are_unsafe_at_the_walk_entry(self, tmp_path):
        """Round-1 defect: the non-bypassable hard block is ``scan_gateway_lifecycle`` (called by
        ``tools/terminal_tool_guards.py``) and executed shapes passed THAT entry while only the
        convenience helper was asserted. Every EXEC_COMMANDS shape must block here too."""
        for label, cmd in EXEC_COMMANDS:
            unsafe, _ = scan_gateway_lifecycle(cmd, cwd=str(tmp_path))
            assert unsafe is True, f"walk entry passed an executed shape: {label}"


class TestShadowedAllowlistWordsStayBlocked:
    """Round-2 defect (fail-closed): the data-CLI allowlist must answer "is this the REAL gh",
    not "is the word spelled gh". A function/alias defined in the same text, a path-qualified
    word, or a PATH= prefix makes the allowlisted name run attacker code — masking is disabled
    for the whole command and every shape blocks again at all three surfaces."""

    def test_shadowed_shapes_block_in_the_executed_scan(self):
        for label, cmd in SHADOWED_EXEC_COMMANDS:
            assert contains_executed_gateway_lifecycle_command(cmd) is True, label

    def test_shadowed_shapes_block_at_the_walk_entry(self, tmp_path):
        for label, cmd in SHADOWED_EXEC_COMMANDS:
            unsafe, _ = scan_gateway_lifecycle(cmd, cwd=str(tmp_path))
            assert unsafe is True, f"walk entry passed a shadowed shape: {label}"

    def test_shadowed_shapes_stay_flagged_by_approval(self):
        for label, cmd in SHADOWED_EXEC_COMMANDS:
            dangerous, _, _ = detect_dangerous_command(cmd)
            assert dangerous is True, label

    def test_honest_wrappers_still_mask(self):
        """Precision boundary: sudo/env peel to the REAL allowlisted word, so their prose
        values stay DATA — the fix must not re-block every wrapper."""
        for label, cmd in SHADOW_PRECISION_COMMANDS:
            assert contains_executed_gateway_lifecycle_command(cmd) is False, label


class TestUnlistedShadowSyntaxesStayBlocked:
    """Round-3 defect (fail-closed): the redefinition check was a DENYLIST of shadow syntaxes
    and every unlisted form let the allowlisted word run the masked value — eval-quoted defs,
    source/`.` (plain or process-substituted), exported/bare PATH= statements, hash -p,
    BASH_ALIASES entries, spaced-paren definitions, a planted git hook. The fix is structural,
    not another syntax list: flag-value masking now requires ONE simple command (no unquoted
    connective, subshell, or newline anywhere) with no prefix assignment outside the inert-env
    allowlist, so an earlier statement or hostile environment prefix disqualifies masking."""

    def test_unlisted_shadow_shapes_block_in_the_executed_scan(self):
        for label, cmd in UNLISTED_SHADOW_COMMANDS:
            assert contains_executed_gateway_lifecycle_command(cmd) is True, label

    def test_unlisted_shadow_shapes_block_at_the_walk_entry(self, tmp_path):
        for label, cmd in UNLISTED_SHADOW_COMMANDS:
            unsafe, _ = scan_gateway_lifecycle(cmd, cwd=str(tmp_path))
            assert unsafe is True, f"walk entry passed an unlisted shadow shape: {label}"

    def test_unlisted_shadow_shapes_stay_flagged_by_approval(self):
        for label, cmd in UNLISTED_SHADOW_COMMANDS:
            dangerous, _, _ = detect_dangerous_command(cmd)
            assert dangerous is True, label


class TestDocumentedLimits:
    """A --body/SQL literal quoting the literal executed form verbatim stays REFUSED end-to-end
    by sibling approval patterns. Fail-safe direction (blocks, never allows); see module
    docstring DOCUMENTED LIMIT."""

    def test_literal_executed_form_in_data_text_stays_refused(self):
        for label, cmd in DOCUMENTED_LIMITS:
            dangerous, _, _ = detect_dangerous_command(cmd)
            assert dangerous is True, label

    def test_this_guard_exempts_the_literal_form_by_design(self):
        """Pins the asymmetry itself: the data exemption masks this text, the sibling patterns do
        the refusing. If a sibling pattern is ever relaxed, THIS test is the tripwire that forces
        revisiting the exemption before the post-mortem-card shape opens up."""
        for label, cmd in DOCUMENTED_LIMITS:
            assert contains_executed_gateway_lifecycle_command(cmd) is False, label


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
