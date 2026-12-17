"""t_80ca7a94: the row-projection budget pass must change cost, never bytes.

Three walls, in the order the pass was taken:

1. FROZEN-LEGACY EQUivalence — the preview projection SQL (the eligibility WHERE and the
   output CASE) is replayed row-by-row over a content corpus and must match, byte for byte,
   the expressions copied verbatim from main@4287ab6ef4 (before the capped-projection pass).
   The corpus covers: whitespace-leading payloads (the guard's fallback), scaffold size
   boundaries 799/800/801, merged-delimiter shapes, standalone summaries with and without a
   force-user remainder, 200 KB payloads, a 2000-newline prefix, emoji (SUBSTR counts
   characters, REPLACE folds bytes — the cap must keep the two in step), candidate ordering,
   hidden/inactive skipping, and the empty session.

2. BUDGET (structural) — the hot preview branches materialize only a bounded window of
   ``m.content``; the one full-content fold left is the whitespace-leading fallback.

3. DECODE BUDGET — converting one listing row decodes ``model_config`` at most once, the
   marker-lift skip-gate can never skip a payload that could contain a decodable marker
   (escaped-key forms still decode), and corrupt/deeply-nested cells keep their exact
   existing exception and flag behavior.
"""

import json
import sqlite3
import time

import pytest

from persistence.sqlite.conversation._store import sql_common as sc
from persistence.sqlite.conversation._store.core import _session_row_dict
from persistence.sqlite.conversation.sessions import session_record


# ── frozen legacy: verbatim from persistence/sqlite/conversation/_store/sql_common.py
#    at main@4287ab6ef4 (t_80ca7a94 baseline). This text is the preview spec: a refactor
#    may change HOW the expression computes, never WHAT a row evaluates to.
def _legacy_ltrim(expression):
    return f"LTRIM({expression}, {sc._SQL_WHITESPACE})"


def _legacy_starts_with(expression, prefixes):
    trimmed = _legacy_ltrim(expression)
    return "(" + " OR ".join(
        f"SUBSTR({trimmed}, 1, {len(p)}) = {sc._sql_literal(p)}" for p in prefixes) + ")"


def _legacy_preview_raw_select(session_id_expr="s.id"):
    ws = sc._SQL_WHITESPACE
    win = sc._PREVIEW_SCAFFOLD_WINDOW
    L = sc._sql_literal
    prefixes = sc._PREVIEW_SUMMARY_PREFIXES
    delim, end, hdr = sc._MERGED_SUMMARY_DELIMITER, sc._SUMMARY_END_MARKER, sc._MERGED_PRIOR_CONTEXT_HEADER
    content = "REPLACE(REPLACE(m.content, X'0A', ' '), X'0D', ' ')"  # _PREVIEW_CONTENT_SQL
    scaffolded = (f"(m.content LIKE '{sc.SKILL_SCAFFOLD_SQL_LIKE}'"
                  f" OR m.content LIKE '{sc.AUTO_LOAD_SCAFFOLD_SQL_LIKE}')")
    standalone = _legacy_starts_with("m.content", prefixes)
    merged_after = f"SUBSTR(m.content, INSTR(m.content, {L(delim)}) + {len(delim)})"
    merged = f"(INSTR(m.content, {L(delim)}) > 0 AND {_legacy_starts_with(merged_after, prefixes)})"
    prior = f"TRIM(SUBSTR(m.content, 1, INSTR(m.content, {L(delim)}) - 1), {ws})"
    prior_ltrimmed = f"LTRIM({prior}, {ws})"
    prior_unwrapped = (f"CASE WHEN SUBSTR({prior_ltrimmed}, 1, {len(hdr)}) = {L(hdr)}"
                       f" THEN LTRIM(SUBSTR({prior_ltrimmed}, {len(hdr) + 1}), {ws})"
                       f" ELSE {prior} END")
    force = f"SUBSTR(m.content, INSTR(m.content, {L(end)}) + {len(end)})"
    eligible = (f"(COALESCE(m.display_kind, '') <> 'hidden'"
        f" AND ((NOT {standalone} AND NOT {merged})"
        f" OR ({standalone} AND INSTR(m.content, {L(end)}) > 0"
        f" AND LENGTH(TRIM({force}, {ws})) > 0)"
        f" OR ({merged} AND LENGTH(TRIM({prior_unwrapped}, {ws})) > 0)))")
    raw = (f"CASE WHEN {standalone} THEN {force}"
        f" WHEN {merged} THEN {prior_unwrapped}"
        f" WHEN {scaffolded} AND LENGTH(m.content) > {win * 2}"
        f" THEN SUBSTR({content}, 1, {win}) || '{sc.SKILL_EXCERPT_JOINT}'"
        f" || SUBSTR({content}, -{win})"
        f" WHEN {scaffolded} THEN SUBSTR({content}, 1, {win * 2})"
        f" ELSE SUBSTR(LTRIM({content}, {ws}), 1, {sc._PREVIEW_HEAD_CHARS}) END")
    return (f"COALESCE((SELECT {raw} FROM messages m INDEXED BY idx_messages_session"
        f" WHERE m.session_id = {session_id_expr} AND m.role = 'user' AND m.content IS NOT NULL"
        f" AND {eligible} ORDER BY m.timestamp, m.id LIMIT 1), '')")
# ── end frozen legacy


def _msg(content, role="user", active=1, display_kind=None):
    return (content, role, active, display_kind)


_SCAFFOLD_PREFIX = "[IMPORTANT: The user has invoked the foo skill]\n"


def _scaffold_of_length(total):
    pad = total - len(_SCAFFOLD_PREFIX)
    assert pad >= 0
    return _SCAFFOLD_PREFIX + "m" * pad


_CORPUS = [
    # (session name, messages)
    ("plain", [_msg("hello world")]),
    ("empty-content", [_msg("")]),
    ("empty-session", []),
    ("lead-space", [_msg("     five spaces then text")]),
    ("lead-newlines", [_msg("\n\n\n\nfour returns then text")]),
    ("lead-mixed-ws", [_msg("\t \r\n mixed then text")]),
    ("all-ws", [_msg("  \t\n\r  \n  ")]),
    ("long-70", [_msg("x" * 70)]),
    ("exact-63", [_msg("y" * 63)]),
    ("ws-63-then", [_msg(" " * 63 + "tail after 63 spaces")]),
    ("ws-62-then", [_msg(" " * 62 + "x" * 70)]),
    ("huge-ws-prefix", [_msg("\n" * 2000 + "after two thousand newlines" + "z" * 3000)]),
    ("crlf", [_msg("line1\r\nline2\nline3\r")]),
    ("nul", [_msg("a\x00b")]),
    ("emoji", [_msg("🤖" * 500)]),
    ("unicode", [_msg("héllo ünicode\nnext line here")]),
    ("huge-plain", [_msg("u" * 200000)]),
    ("joint-literal", [_msg("text \x1e more text — not a scaffold")]),
    ("scaffold-short", [_msg(_SCAFFOLD_PREFIX + "b" * 400)]),
    ("scaffold-799", [_msg(_scaffold_of_length(799))]),
    ("scaffold-800", [_msg(_scaffold_of_length(800))]),
    ("scaffold-801", [_msg(_scaffold_of_length(801))]),
    ("scaffold-long", [_msg(_SCAFFOLD_PREFIX + "m" * 10000 + "UNIQUETAILMARKER")]),
    ("scaffold-ws-lead", [_msg("\n\n" + _SCAFFOLD_PREFIX + "b" * 100)]),
    ("autoload", [_msg('[IMPORTANT: The "deploy" workflow has queued a run')]),
    ("autoload-ws-lead", [_msg("\n[IMPORTANT: The \"deploy\" workflow")]),
    ("standalone-summary", [_msg(
        sc.SUMMARY_PREFIX + " compacted body " + sc._SUMMARY_END_MARKER + "\n real reply here")]),
    ("standalone-lead-ws", [_msg("\n\n" + sc.SUMMARY_PREFIX + " body " + sc._SUMMARY_END_MARKER
                                 + " reply after ws")]),
    ("standalone-ws-remainder", [_msg(
        sc.SUMMARY_PREFIX + " body " + sc._SUMMARY_END_MARKER + "\n \t  ")]),
    ("standalone-long-remainder", [_msg(
        sc.LEGACY_SUMMARY_PREFIX + " body " + sc._SUMMARY_END_MARKER + " r" * 5000)]),
    ("standalone-scaffold-remainder", [_msg(
        sc.SUMMARY_PREFIX + " body " + sc._SUMMARY_END_MARKER + " " + _SCAFFOLD_PREFIX
        + "b" * 2000)]),
    ("merged", [_msg("prior text here" + sc._MERGED_SUMMARY_DELIMITER + "\n"
                     + sc.SUMMARY_PREFIX + " summary body")]),
    ("merged-header-prior", [_msg(sc._MERGED_PRIOR_CONTEXT_HEADER + " old turns\n"
                                  + sc._MERGED_SUMMARY_DELIMITER + "\n"
                                  + sc.SUMMARY_PREFIX + " s " + sc._SUMMARY_END_MARKER + " rem")]),
    ("merged-ws-prior", [_msg("\n  \n" + "p" * 500 + sc._MERGED_SUMMARY_DELIMITER + "\n"
                              + sc.SUMMARY_PREFIX + " s")]),
    ("merged-delimiter-only", [_msg("a" + sc._MERGED_SUMMARY_DELIMITER + "b" * 5000)]),
    ("delimiter-inside-scaffold", [_msg(_SCAFFOLD_PREFIX + sc._MERGED_SUMMARY_DELIMITER
                                        + "x" * 2000)]),
    ("hidden-then-user", [_msg("hidden first", display_kind="hidden"),
                          _msg("visible second")]),
    ("first-wins-no-active-filter", [_msg("inactive first", active=0), _msg("second")]),
    ("null-content", [_msg(None), _msg("after null")]),
    ("assistant-scaffold-first", [_msg("tool noise", role="tool"),
                                  _msg(_SCAFFOLD_PREFIX + "a" * 900, role="assistant"),
                                  _msg("later user")]),
    ("tool-only", [_msg("just tool noise", role="tool")]),
    ("summary-marker-in-text", [_msg("docs mention " + sc._SUMMARY_END_MARKER + " literally")]),
    ("merged-then-next", [_msg("merged nope" + sc._MERGED_SUMMARY_DELIMITER + "not a summary"),
                          _msg("fallback preview")]),
]


@pytest.fixture
def corpus_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        "CREATE TABLE sessions(id TEXT PRIMARY KEY);"
        "CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, role TEXT,"
        " content TEXT, active INTEGER DEFAULT 1, display_kind TEXT, timestamp REAL);"
        "CREATE INDEX idx_messages_session ON messages(session_id, timestamp);"
    )
    for i, (name, msgs) in enumerate(_CORPUS):
        conn.execute("INSERT INTO sessions VALUES (?)", (name,))
        for j, (content, role, active, display_kind) in enumerate(msgs):
            conn.execute(
                "INSERT INTO messages(id, session_id, role, content, active, display_kind,"
                " timestamp) VALUES (?,?,?,?,?,?,?)",
                (i * 100 + j, name, role, content, active, display_kind, j),
            )
    yield conn
    conn.close()


def _current_preview(session_id_expr="s.id"):
    # The module ships the column with its alias baked in; the comparison wants the bare expression.
    return sc._sql_preview_raw(session_id_expr).removesuffix(" AS _preview_raw")


def test_preview_projection_matches_frozen_legacy_row_by_row(corpus_db):
    """The whole point: the capped/guarded projection returns, for every corpus row, the exact
    bytes the pre-t_80ca7a94 expression returned — including the pathological whitespace,
    boundary and unicode shapes."""
    rows = corpus_db.execute(
        f"SELECT s.id AS name, {_legacy_preview_raw_select()} AS legacy,"
        " "
        f"{_current_preview()} AS current FROM sessions s ORDER BY s.id"
    ).fetchall()
    assert len(rows) == len(_CORPUS)
    for row in rows:
        assert row["current"] == row["legacy"], f"preview drift on corpus session {row['name']!r}"


def test_preview_projection_agrees_for_explicit_session_key(corpus_db):
    """The builder's session-id expression argument (used by the browse tip path) stays wired."""
    rows = corpus_db.execute(
        f"SELECT s.id AS name, {_legacy_preview_raw_select('s.id')} AS legacy,"
        f" {_current_preview('s.id')} AS current FROM sessions s ORDER BY s.id"
    ).fetchall()
    for row in rows:
        assert row["current"] == row["legacy"], row["name"]


# ── budget (structural): the hot branches materialize a window, not the payload ────────

def test_preview_head_branch_folds_only_the_head_window():
    raw = sc._sql_preview_raw()
    # The fast 63-char branch folds a 63-char slice…
    assert f"REPLACE(REPLACE(SUBSTR(m.content, 1, {sc._PREVIEW_HEAD_CHARS}), X'0A'" in raw
    # …the scaffold branches fold their windows…
    assert f"REPLACE(REPLACE(SUBSTR(m.content, 1, {sc._PREVIEW_SCAFFOLD_WINDOW}), X'0A'" in raw
    assert f"REPLACE(REPLACE(SUBSTR(m.content, -{sc._PREVIEW_SCAFFOLD_WINDOW}), X'0A'" in raw
    # …and exactly ONE full-content fold remains: the whitespace-leading fallback branch.
    assert raw.count("REPLACE(REPLACE(m.content,") == 1


def test_starts_with_guards_the_trim_materialization():
    """LTRIM on a non-whitespace-leading payload copies the whole content just to hand back
    the same bytes; the guard must route the common case around it (byte-identically)."""
    guarded = sc._sql_starts_with("m.content", ("AB", "CD"))
    assert guarded.startswith("(CASE WHEN SUBSTR(m.content, 1, 1) NOT IN")
    fast, _, slow = guarded.partition(" ELSE ")
    assert "LTRIM" not in fast  # the hot branch never trims (hence never copies)
    assert slow.count("LTRIM(m.content,") == 2  # the fallback keeps the legacy per-prefix shape


# ── decode budget: one row conversion, at most one model_config decode ─────────────────

@pytest.fixture
def loads_log(monkeypatch):
    calls = []
    real = json.loads

    def spy(text, *args, **kwargs):
        calls.append(text if isinstance(text, str) else type(text).__name__)
        return real(text, *args, **kwargs)

    monkeypatch.setattr(json, "loads", spy)
    return calls


def _bare_row(**overrides):
    row = {"id": "sess-1", "source": "cli", "started_at": time.time()}
    row.update(overrides)
    return row


def _store_row(**values):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    cols = {"id": "TEXT", "model_config": "TEXT"}
    for extra in ("_reset_from", "_branched_from"):
        if extra in values:
            cols[extra] = "TEXT"
    conn.execute(f"CREATE TABLE s({', '.join(f'{k} {v}' for k, v in cols.items())})")
    conn.execute(f"INSERT INTO s VALUES ({', '.join('?' * len(values))})",
                 [values.get(k) for k in cols])
    return conn.execute("SELECT * FROM s").fetchone()


def test_session_record_decodes_model_config_once_without_markers(loads_log):
    big = json.dumps({"model": "gpt-x", "note": "x" * 4000})
    record = session_record(_bare_row(model_config=big))
    assert record.model_config["model"] == "gpt-x"
    assert record.model_config_corrupt is False
    assert len(loads_log) == 1, f"model_config decoded {len(loads_log)}x per row"


def test_session_record_decodes_model_config_once_with_markers(loads_log):
    big = json.dumps({"_reset_from": "sess-parent", "_delegate_from": "boss", "a": "b" * 2000})
    record = session_record(_bare_row(model_config=big))
    assert record.reset_from == "sess-parent"
    assert len(loads_log) == 1


def test_session_record_corrupt_flag_unchanged(loads_log):
    record = session_record(_bare_row(model_config="{not json at all"))
    assert record.model_config == {}
    assert record.model_config_corrupt is True
    assert len(loads_log) == 1


def test_row_dict_marker_lift_skips_decode_without_markers(loads_log):
    big = json.dumps({"model": "gpt-x", "note": "x" * 4000})
    data = _session_row_dict(_store_row(id="a", model_config=big))
    assert data["model_config"] == big  # the cell rides through untouched
    assert "_reset_from" not in data and "_branched_from" not in data
    assert len(loads_log) == 0, "markerless model_config must not be decoded by the lift"


def test_row_dict_marker_lift_still_lifts(loads_log):
    data = _session_row_dict(_store_row(
        id="a", model_config=json.dumps({"_reset_from": " p1 ", "_branched_from": "b1"})))
    assert data["_reset_from"] == "p1" and data["_branched_from"] == "b1"


def test_row_dict_lift_gate_cannot_miss_escaped_marker_keys(loads_log):
    # "\u005freset_from" decodes to the key "_reset_from" — no literal marker text, so a
    # naive substring gate would skip it. The gate must treat ANY escape as marker-capable.
    escaped = '{"\\u005freset_from": "esc-parent", "note": "' + "x" * 2000 + '"}'
    data = _session_row_dict(_store_row(id="a", model_config=escaped))
    assert data.get("_reset_from") == "esc-parent"
    assert len(loads_log) == 1


def test_row_dict_lift_edge_cells_match_legacy_rules(loads_log):
    # Non-string / blank / corrupt / dict / non-dict cells: the lift only ever writes a
    # stripped non-empty string, exactly as the pre-budget code did.
    assert "_reset_from" not in _session_row_dict(
        _store_row(id="a", model_config=json.dumps({"_reset_from": 5})))
    assert "_reset_from" not in _session_row_dict(
        _store_row(id="a", model_config=json.dumps({"_reset_from": "   "})))
    assert "_reset_from" not in _session_row_dict(_store_row(id="a", model_config="{{broken"))
    assert "_branched_from" not in _session_row_dict(_store_row(id="a", model_config=json.dumps([1, 2])))
    assert "_reset_from" not in _session_row_dict(_store_row(id="a", model_config=None))


def test_row_dict_preextracted_markers_still_skip_the_lift(loads_log):
    row = _store_row(id="a", model_config=json.dumps({"_reset_from": "cfg"}),
                     _reset_from="col", _branched_from="bcol")
    data = _session_row_dict(row)
    assert data["_reset_from"] == "col"  # pre-extracted columns win, untouched
    assert len(loads_log) == 0


# ── single-decode helper parity with the two helpers it replaces ───────────────────────

def _legacy_pair(raw):
    """(config, corrupt) exactly as session_record computed them before the budget pass."""
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            config = {}
        else:
            config = dict(parsed) if isinstance(parsed, dict) else {}
    elif isinstance(raw, dict):
        config, parsed = dict(raw), object()
    else:
        config, parsed = {}, object()
    if isinstance(raw, str) and raw.strip():
        try:
            json.loads(raw)
        except (ValueError, RecursionError):
            corrupt = True
        else:
            corrupt = False
    else:
        corrupt = False
    return config, corrupt


def test_model_config_single_decode_parity():
    from persistence.conversation.sessions import parse_model_config_and_corruption
    payloads = [
        None, "", "   ", "[]", "{}", "[1,2]", '"str"', "5",
        json.dumps({"a": 1, "_reset_from": "p"}),
        json.dumps({"model": "m", "note": "x" * 3000}),
        "{broken", "\x00junk", "not json",
        dict(b=2), {"_branched_from": "b"},
    ]
    for raw in payloads:
        assert parse_model_config_and_corruption(raw) == _legacy_pair(raw), repr(raw)[:60]


def test_model_config_single_decode_deep_nesting_matches_legacy_exception():
    from persistence.conversation.sessions import parse_model_config_and_corruption
    deep = "[" * 100000
    with pytest.raises(RecursionError):
        _legacy_pair(deep)
    with pytest.raises(RecursionError):
        parse_model_config_and_corruption(deep)
