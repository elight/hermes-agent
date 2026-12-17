"""kanban-board-pause — pause/resume kanban dispatch per board from chat.

Slash commands
    /kanban-pause [<board>]    stop new dispatch on one board, or ALL boards
    /kanban-resume [<board>]   undo it (no arg resumes everything)

Mechanism
    The embedded gateway dispatcher (``gateway.kanban_watchers_dispatcher``)
    enumerates the boards it ticks through the module-level ``_board_slugs``.
    This plugin wraps that one function: paused slugs are filtered out of the
    enumeration, which stops board dispatch AND auto-decompose AND keeps the
    "ready queue non-empty but nothing spawning" health probe quiet for
    paused boards — one gate, three behaviours. It never touches in-flight
    workers, mirroring the global ``hermes pause`` (ESTOP) semantics.

State
    ``<kanban home>/kanban-board-pause/paused.json``::

        {"version": 1, "updated_at": iso, "boards": {"<slug>|__all__": {"paused_at": iso, "reason": str|null}}}

    Missing file = nothing paused. An unreadable/corrupt file fails SAFE:
    dispatch is treated as fully paused (same doctrine as ESTOP). Fix by
    deleting the file or running ``/kanban-resume`` (clears everything).

State format and migration (incident 2026-11-28, board island-of-misfit-cards)
    An estate-wide plugin push put this envelope format on every profile while
    a long-lived process still running the pre-envelope writer (bare boards
    dict, ``STATE_VERSION`` 0) later cleared the pause list in the OLD dialect.
    The then-new validator rejected the bare dict as corrupt. The lesson, and
    the reason the code below is written the way it is:

    * Desktop and web controls mean mixed plugin generations are STEADY STATE,
      not a transition window. The reader accepts N-1 writes permanently; a
      one-shot migrate-on-upgrade cannot work when an old writer is still
      alive and will keep writing its dialect.
    * A format bump must ship its migration in the same change. The chain is
      applied as a LOOP of single steps (``_MIGRATIONS[N]`` turns dialect N
      into dialect N+1), so a bump only ever registers one step and every
      older dialect still walks forward to the current shape.
    * A top-level ``version`` key always means the envelope dialect: an
      explicit version outside ``1..STATE_VERSION`` (0, negative, future) is
      UNRECOGNIZABLE and fails safe — the reader never re-wraps a file it
      does not understand. v0 is detected structurally: a bare boards
      mapping with no ``version`` key at all.
    * Migration rewrites are atomic (temp file + ``os.replace``) and best
      effort: a failed rewrite never fails the read and never touches the
      original file. paused.json is never deleted as a repair.

Limitations
    * The gate lives in the process that loaded this plugin. The embedded
      gateway dispatcher is the default dispatch path; if you run the
      external ``hermes kanban daemon`` (``kanban.dispatch_in_gateway:
      false``), that process does not consult this state.
    * ``hermes kanban dispatch`` (manual one-shot) also bypasses the pause,
      like it bypasses the dispatcher's settings by design.
    * Gateway/TUI injection of failures into the session requires
      ``plugins.entries.kanban-board-pause.allow_gateway_injection: true``.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from datetime import datetime, UTC
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger("hermes.plugins.kanban_board_pause")

# Pseudo-slug stored in the state file to mean "every board, including ones created later".
_ALL = "__all__"

_STATE_DIRNAME = "kanban-board-pause"
_STATE_FILENAME = "paused.json"

# Envelope format written by this generation. v0 (implicit) is the legacy
# pre-envelope dialect: the bare boards mapping at the top level, NO version
# key — it is detected structurally, never by a version number, so it stays
# separate from envelope versions. FORMAT BUMP RECIPE: raise STATE_VERSION and
# register ``_MIGRATIONS[N]`` (N = the old STATE_VERSION) in the SAME change;
# that one entry turns dialect N into dialect N+1. ``_load_boards`` applies
# the steps in a loop, so every older dialect (v0 included, permanently —
# mixed generations are steady state, see module docstring) still walks
# forward to the current shape.
STATE_VERSION = 1

_gate_lock = threading.Lock()
_gate_installed = False
_logged_holds: set[str] = set()


# --------------------------------------------------------------------------
# state file
# --------------------------------------------------------------------------


def _state_path() -> Path:
    """``<kanban home>/kanban-board-pause/paused.json``.

    Lives with the boards (``kanban_home()`` = ``HERMES_KANBAN_HOME`` else the
    shared Hermes root), NOT the profile home: kanban boards are shared across
    profiles by design, so a pause issued from any profile must be seen by the
    dispatcher, and vice versa.
    """
    try:
        from hermes_cli.kanban_db import kanban_home

        root = Path(kanban_home())
    except Exception:
        from hermes_constants import get_hermes_home

        root = Path(get_hermes_home())
    return root / _STATE_DIRNAME / _STATE_FILENAME


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _migrate_v0_to_v1(raw: dict) -> dict:
    """v0 (pre-envelope) -> v1: wrap the bare boards mapping in the envelope.

    Contract: consumes the v0 *dialect* (a bare boards mapping, guaranteed by
    the structural detection in ``_detect_version``) and produces the v1
    dialect exactly — never "the current shape" (the loader runs the chain one
    step at a time; see ``_MIGRATIONS``).

    The v0 writer emitted ``{"<slug>": {"paused_at": ..., "reason": ...}, ...}``
    directly at the top level; board keys and entry bodies are carried over
    untouched. ``updated_at`` is the migration time — the old format recorded
    no envelope timestamp.
    """
    return {"version": 1, "updated_at": _now_iso(), "boards": dict(raw)}


# version -> migrate(dialect of `version`) -> dialect of version+1.
# Each step must produce EXACTLY the version+1 envelope (the loader verifies
# ``raw["version"] == version+1`` and a dict ``boards`` after every step).
# Keys are versions this reader ACCEPTS but cannot write natively.
_MIGRATIONS: dict[int, Callable[[dict], dict]] = {0: _migrate_v0_to_v1}


def _detect_version(raw: Any) -> Optional[int]:
    """The dialect of a parsed state file, or None when nothing fits.

    Two mutually exclusive dialects, discriminated by the ``version`` key:

    * A top-level ``version`` key means the ENVELOPE dialect. Only an int
      (non-bool) version in ``1..STATE_VERSION`` with a dict ``boards`` is
      recognized; anything else — ``version`` 0, negative, a future value,
      a bool/string, a missing/non-dict ``boards`` — returns None so the
      caller fails safe. An explicit version is never fed to a migration
      written for a different dialect (that re-wrap lost real boards once:
      review round 1, 2026-11-30).
    * No ``version`` key: legacy v0, a bare boards mapping — every value an
      entry dict. v0 acceptance is permanent (mixed plugin generations are
      steady state). A board slug literally named "version" in a v0 file is
      therefore unreadable by design: over-pausing (fail-safe) beats
      silently mis-attributing pause state.
    """
    if isinstance(raw, dict):
        if "version" in raw:
            version = raw["version"]
            if (
                isinstance(version, int)
                and not isinstance(version, bool)
                and 1 <= version <= STATE_VERSION
                and isinstance(raw.get("boards"), dict)
            ):
                return version
            return None
        if all(isinstance(v, dict) for v in raw.values()):
            return 0
    return None


def _write_atomic(path: Path, payload: dict) -> None:
    """Write *payload* to *path* atomically (temp file in the same dir + replace).

    A crashed writer can therefore never leave a half-written paused.json:
    readers see either the old file or the new one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".paused-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _migrate_on_read(path: Path, envelope: dict) -> None:
    """Rewrite a legacy state file as the current envelope, atomically.

    Best effort: the boards are already parsed, so a failed rewrite (read-only
    volume, permission wall) only logs — it must never fail the read, and it
    never touches the original file. The migration is retried by the next save.
    ``os.replace`` swaps a complete new file over the old one; paused.json is
    never deleted as a repair.
    """
    try:
        _write_atomic(path, envelope)
    except OSError as exc:
        logger.warning(
            "kanban-board-pause: could not migrate %s to the v%d envelope (%s); "
            "reading it as legacy for now — the next save will retry",
            path,
            STATE_VERSION,
            exc,
        )


def _load_boards() -> dict:
    """The ``boards`` mapping from the state file; {} when it does not exist.

    Legacy dialects are accepted and rewritten to the current envelope on
    read (atomically; ``updated_at`` then reflects the migration, not a
    state change). The migration chain is a LOOP, not a lookup: dialect
    ``N`` is stepped ``N -> N+1`` by ``_MIGRATIONS[N]`` repeatedly until it
    reaches STATE_VERSION, verifying each step's output shape before
    continuing, so a bump only ever registers one step and no dialect can
    jump past a step or stall below the current version. Raises on a
    present-but-unreadable or unrecognizable file — always naming the file
    path — so callers can distinguish "nothing paused" from "state unknown".
    """
    path = _state_path()
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON ({exc})") from exc
    except OSError as exc:
        raise OSError(f"cannot read {path}: {exc}") from exc
    version = _detect_version(raw)
    if version is None or version < 0 or version > STATE_VERSION:
        raise ValueError(
            f"{path} must be a legacy bare boards mapping (no 'version' key) "
            f"or an envelope with an int 'version' in 1..{STATE_VERSION} and a "
            f"'boards' object; repair it by hand or delete it (dispatch fails "
            f"safe as PAUSED until you do)"
        )
    original_version = version
    while version < STATE_VERSION:
        migrate = _MIGRATIONS.get(version)
        if migrate is None:
            raise ValueError(
                f"{path} is state format version {version} and this reader has "
                f"no migration step {version}->{version + 1}; repair it by hand "
                f"or delete it (dispatch fails safe as PAUSED until you do)"
            )
        raw = migrate(raw)
        version += 1
        if (
            not isinstance(raw, dict)
            or raw.get("version") != version
            or not isinstance(raw.get("boards"), dict)
        ):
            raise ValueError(
                f"internal error: migration step {version - 1}->{version} "
                f"produced an invalid envelope; {path} left untouched "
                f"(dispatch fails safe as PAUSED)"
            )
    if version != original_version:
        _migrate_on_read(path, raw)
    return raw["boards"]


def _save_boards(boards: dict) -> None:
    """Persist the pause state atomically in the current envelope format."""
    path = _state_path()
    _write_atomic(
        path, {"version": STATE_VERSION, "updated_at": _now_iso(), "boards": boards}
    )


def _paused_set() -> set:
    """Slugs currently paused for the dispatcher gate; {_ALL} means "everything".

    Fail-safe: a corrupt state file is reported as fully paused, never as
    "dispatch everything" — the operator reached for pause on purpose.
    """
    try:
        boards = _load_boards()
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as exc:
        _log_hold(
            "_corrupt",
            "kanban-board-pause: %s is unreadable (%s); treating dispatch as "
            "PAUSED (ESTOP doctrine). Delete the file or run /kanban-resume.",
            _state_path(),
            exc,
        )
        return {_ALL}
    return {str(k) for k in boards}


def _log_hold(key: str, fmt: str, *args: Any) -> None:
    """Log each hold transition once, not once per dispatcher tick."""
    with _gate_lock:
        if key in _logged_holds:
            return
        _logged_holds.add(key)
    logger.warning(fmt, *args)


# --------------------------------------------------------------------------
# dispatcher gate
# --------------------------------------------------------------------------


def _install_gate() -> bool:
    """Wrap ``gateway.kanban_watchers_dispatcher._board_slugs`` to drop paused boards.

    ``tick_once`` (spawning), ``auto_decompose_tick`` and ``ready_nonempty``
    (the stuck-dispatch health probe) all enumerate boards through this one
    function, so the single wrap covers all three. Idempotent; never raises —
    returns False when the dispatcher module cannot be imported (a surface
    without gateway code), True once the gate is live.
    """
    global _gate_installed
    with _gate_lock:
        if _gate_installed:
            return True
        try:
            import gateway.kanban_watchers_dispatcher as disp
        except Exception as exc:  # pragma: no cover - surface without gateway code
            logger.warning(
                "kanban-board-pause: dispatcher module unavailable (%s); the pause "
                "state is still recorded, but only a gateway that loads this plugin "
                "will honour it",
                exc,
            )
            return False
        if getattr(disp, "_kanban_board_pause_gate", False):
            _gate_installed = True
            return True
        original = disp._board_slugs

        def gated_board_slugs(kb: Any) -> list:
            slugs = original(kb)
            paused = _paused_set()
            if not paused:
                with _gate_lock:
                    _logged_holds.clear()
                return slugs
            if _ALL in paused:
                _log_hold(
                    _ALL,
                    "kanban-board-pause: all boards paused; dispatcher skipping every "
                    "board this tick (/kanban-resume to lift)",
                )
                return []
            held = [s for s in slugs if s in paused]
            if not held:
                return slugs
            _log_hold(
                ",".join(sorted(held)),
                "kanban-board-pause: board(s) %s paused; dispatcher holding new work "
                "(/kanban-resume %s to lift)",
                ", ".join(sorted(held)),
                held[0],
            )
            return [s for s in slugs if s not in paused]

        disp._board_slugs = gated_board_slugs
        disp._kanban_board_pause_gate = True
        _gate_installed = True
        logger.info(
            "kanban-board-pause: dispatcher gate installed "
            "(/kanban-pause and /kanban-resume are active)"
        )
        return True


# --------------------------------------------------------------------------
# board resolution + command core
# --------------------------------------------------------------------------


class BoardPauseError(RuntimeError):
    """A user-facing command failure (unknown board, unreadable state, ...)."""


def _known_boards() -> dict:
    """slug -> display name for every live (non-archived) board."""
    try:
        from hermes_cli import kanban_db as kb

        boards = kb.list_boards(include_archived=False)
    except Exception as exc:
        raise BoardPauseError(f"could not enumerate kanban boards: {exc}") from exc
    out: dict[str, str] = {}
    for meta in boards:
        slug = str(meta.get("slug") or kb.DEFAULT_BOARD)
        out[slug] = str(meta.get("display_name") or slug)
    return out


def _resolve_board(arg: str, boards: dict) -> Optional[str]:
    """Match *arg* to a board slug (exact slug, then case-insensitive display name)."""
    if arg in boards:
        return arg
    needle = arg.casefold()
    for slug, display in boards.items():
        if slug.casefold() == needle or display.casefold() == needle:
            return slug
    return None


def _fmt_paused(boards: dict, known: dict) -> str:
    if _ALL in boards:
        return "all boards (including any created while paused)"
    if not boards:
        return "nothing"
    return ", ".join(sorted(known.get(slug, slug) for slug in boards))


def _run_command(kind: str, raw_args: str) -> str:
    """Execute a pause/resume and return the user-facing status line.

    Raises BoardPauseError for anything the agent should get to react to.
    """
    arg = (raw_args or "").strip()
    if len(arg.split()) > 1:
        raise BoardPauseError(
            f"expected at most one board name, got {arg!r}. "
            "Usage: /kanban-" + kind + " [<board>]"
        )
    known = _known_boards()
    try:
        paused = _load_boards()
    except FileNotFoundError:
        paused = {}
    except (OSError, ValueError) as exc:
        # The explicit error beats the fail-safe default here: the operator
        # is issuing a command, so tell them the state is corrupt.
        raise BoardPauseError(
            f"pause state at {_state_path()} is corrupt ({exc}); fix or delete it and retry"
        ) from exc

    if kind == "pause":
        if not arg:
            if _ALL in paused:
                return f"⏸️ Already paused: {_fmt_paused(paused, known)}."
            paused[_ALL] = _entry()
            _save_boards(paused)
            return (
                f"⏸️ Paused ALL kanban boards ({', '.join(sorted(known))}). New workers stop "
                "spawning on the next dispatcher tick; running workers finish normally. "
                "/kanban-resume to lift."
            )
        slug = _resolve_board(arg, known)
        if slug is None:
            raise BoardPauseError(
                f"unknown kanban board {arg!r}. Known boards: {', '.join(sorted(known))}."
            )
        if slug in paused or _ALL in paused:
            return (
                f"⏸️ Board '{slug}' is already covered by the current pause "
                f"({_fmt_paused(paused, known)})."
            )
        paused[slug] = _entry()
        _save_boards(paused)
        return (
            f"⏸️ Paused kanban board '{slug}'. New workers stop spawning on the next "
            f"dispatcher tick; running workers finish normally. Now paused: "
            f"{_fmt_paused(paused, known)}."
        )

    # resume
    if not arg:
        if not paused:
            return "▶️ Nothing was paused; dispatch is running normally on every board."
        resumed = _fmt_paused(paused, known)
        _save_boards({})
        return f"▶️ Resumed all kanban boards (was paused: {resumed}). Dispatch resumes next tick."
    slug = _resolve_board(arg, known)
    if slug is None:
        raise BoardPauseError(
            f"unknown kanban board {arg!r}. Known boards: {', '.join(sorted(known))}."
        )
    if _ALL in paused:
        # Resume one board out of a global pause: everything else stays held.
        remaining = {
            s: _entry(
                f"carried over from a global pause on "
                f"{paused[_ALL].get('paused_at') if isinstance(paused[_ALL], dict) else '?'}"
            )
            for s in known
            if s != slug
        }
        paused = {**remaining, **{k: v for k, v in paused.items() if k == slug}}
        paused.pop(slug, None)
        _save_boards(paused)
        still = _fmt_paused(paused, known)
        return (
            f"▶️ Resumed kanban board '{slug}'. Other boards stay paused: {still}. "
            "/kanban-resume (no arg) to lift everything."
        )
    if slug not in paused:
        return (
            f"▶️ Board '{slug}' was not paused; nothing to resume. Currently paused: "
            f"{_fmt_paused(paused, known)}."
        )
    paused.pop(slug)
    _save_boards(paused)
    return (
        f"▶️ Resumed kanban board '{slug}'. Dispatch resumes next tick. Still paused: "
        f"{_fmt_paused(paused, known)}."
    )


def _entry(reason: Optional[str] = None) -> dict:
    return {"paused_at": _now_iso(), "reason": reason}


# --------------------------------------------------------------------------
# slash-command wiring
# --------------------------------------------------------------------------


def _feed_failure_to_agent(
    ctx: Any, kind: str, detail: str, session_key: Optional[str]
) -> str:
    """Queue the failure into the calling session so the current agent reacts.

    Returns a short note appended to the command's echoed output.
    """
    message = (
        f"The `/kanban-{kind}` command just FAILED: {detail}\n"
        "Investigate why the kanban pause/resume failed and tell the user what happened "
        "and what to do next. The raw command output already told the user the same."
    )
    try:
        ok = bool(ctx.inject_message(message, "user", session_key=session_key or None))
    except Exception as exc:  # injection must never mask the original error
        logger.warning(
            "kanban-board-pause: failure injection raised: %s", exc, exc_info=True
        )
        ok = False
    if ok:
        return "The failure was also fed into this chat so the agent can respond to it."
    return (
        "Could not feed the failure into the session automatically (consent gate or no live "
        "session; see plugins.entries.kanban-board-pause.allow_gateway_injection)."
    )


def _make_handler(ctx: Any, kind: str):
    def handler(raw_args: str, *, session_key: str = "", **_context: Any) -> str:
        try:
            return _run_command(kind, raw_args)
        except BoardPauseError as exc:
            note = _feed_failure_to_agent(ctx, kind, str(exc), session_key)
            return f"❌ /kanban-{kind} failed: {exc}\n{note}"
        except (
            Exception
        ) as exc:  # unexpected: same treatment — the agent gets the stack summary
            logger.exception("kanban-board-pause: unexpected /kanban-%s error", kind)
            note = _feed_failure_to_agent(
                ctx, kind, f"unexpected error: {exc}", session_key
            )
            return f"❌ /kanban-{kind} failed unexpectedly: {exc}\n{note}"

    return handler


def register(ctx) -> None:
    gate_ok = _install_gate()
    ctx.register_command(
        "kanban-pause",
        handler=_make_handler(ctx, "pause"),
        description="Pause kanban dispatch on one board (no arg = all boards). Running workers finish.",
        args_hint="[<board>]",
    )
    ctx.register_command(
        "kanban-resume",
        handler=_make_handler(ctx, "resume"),
        description="Resume kanban dispatch on one board (no arg = all boards).",
        args_hint="[<board>]",
    )
    if gate_ok:
        logger.info("kanban-board-pause: registered /kanban-pause and /kanban-resume")
