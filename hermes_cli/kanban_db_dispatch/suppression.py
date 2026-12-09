# house: t_7dcb7881 — spawns are deferred while the assignee profile is parked
"""Why a dispatcher tick with a non-empty ready queue spawned nothing.

Topic module of ``hermes_cli.kanban_db_dispatch`` (t_69607cbc): home of
``describe_suppression``, its per-board attribution, the cap-source honesty
summary, and the in-tick cap-override recorder. The gateway's "dispatcher
stuck" warning is host-wide — ``bad_ticks`` resets on ANY board's spawn and
``ready_nonempty()`` ORs all boards — so the clause this module builds must
carry the per-board attribution the counter itself lacks, and must name the
per-profile cap when the cap is the binding constraint. Before t_69607cbc the
cap bucket (``skipped_per_profile_capped``) was reported nowhere, so a queue
held back by a legitimate cap printed the same misleading "check profile
health" line as a genuinely broken one.
"""

from __future__ import annotations

from typing import Iterable, Optional

# How many offender ids to name inline before collapsing to "+N more".
_MAX_IDS_PER_GROUP = 3
# How many (board, assignee) groups to name before collapsing the tail.
_MAX_GROUPS = 4


def _held_groups(results: Iterable) -> dict[str, dict[str, list[tuple[str, int]]]]:
    """board -> assignee -> [(task_id, running_count)] capped this tick."""
    out: dict[str, dict[str, list[tuple[str, int]]]] = {}
    for res in results:
        if not getattr(res, "skipped_per_profile_capped", None):
            continue
        board = getattr(res, "board", None) or "this board"
        groups = out.setdefault(board, {})
        for task_id, assignee, current in res.skipped_per_profile_capped:
            groups.setdefault(assignee or "(unassigned)", []).append((task_id, current))
    return out


def _format_groups(groups: dict[str, dict[str, list[tuple[str, int]]]]) -> str:
    parts: list[str] = []
    for board, by_assignee in groups.items():
        # Highest-hold first; ties keep insertion order (deterministic).
        parts.append(f"{board}: {_format_board(by_assignee)}")
    return "; ".join(parts)


def _format_board(by_assignee: dict) -> str:
    """One board's ``assignee=N[ids]`` groups, highest-hold first.

    Ties keep insertion order (deterministic). No board prefix — callers
    place it (t_69607cbc review smoke: the old shared template prefixed
    here AND in ``attribute_held``, doubling the slug in the warning).
    """
    ranked = sorted(by_assignee.items(), key=lambda kv: -len(kv[1]))
    named = []
    for assignee, entries in ranked[:_MAX_GROUPS]:
        ids = [tid for tid, _n in entries[:_MAX_IDS_PER_GROUP]]
        more = len(entries) - len(ids)
        tail = f",+{more}" if more > 0 else ""
        named.append(f"{assignee}={len(entries)}[{','.join(ids)}{tail}]")
    extra = len(ranked) - _MAX_GROUPS
    if extra > 0:
        named.append(f"+{extra} more")
    return ", ".join(named)


def attribute_held(results: list) -> list[str]:
    """One line per board whose queue was cap-held. Empty when nothing capped."""
    groups = _held_groups(results)
    lines: list[str] = []
    for board, by_assignee in groups.items():
        total = sum(len(v) for v in by_assignee.values())
        lines.append(f"held {total} on {board}: {_format_board(by_assignee)}")
    return lines


def describe_suppression(results: Iterable) -> str:
    """Return a clause describing what the last dispatch tick held back.

    Covers the respawn-guard reasons with their task ids (``blocker_auth`` /
    ``recent_success`` / ``active_pr`` — t_b13a4839: counts alone hid WHICH
    cards were held), the rate-limit cooldown, a contended board dispatch
    lock, the memory/CPU-pressure holds, the per-profile concurrency cap
    (``skipped_per_profile_capped`` — deferred, NOT stuck, picked up when the
    assignee frees up; t_69607cbc: before this it was reported nowhere, so a
    cap-bound queue printed the misleading "check profile health" line),
    non-spawnable control-plane assignees, parked assignee profiles
    (``skipped_parked_profile`` — the unpark verb rides along so the operator
    sees the fix without opening the board), and in-tick cap overrides by
    external patches (plugins). When nothing was held back, returns ``""``.
    """
    results = list(results)
    counts: dict[str, int] = {}
    ids: dict[str, list[str]] = {}
    guard_boards: set[str] = set()
    pressure: Optional[str] = None
    cpu: Optional[str] = None
    capped = nonspawnable = 0
    parked = 0
    capped_by: dict[str, int] = {}
    capped_boards: set[str] = set()
    parked_by: dict[str, int] = {}
    parked_boards: set[str] = set()
    cap_overrides: set[tuple[str, Optional[int], int]] = set()
    for res in results:
        if res is None:
            continue
        for task_id, reason in res.respawn_guarded or []:
            counts[reason] = counts.get(reason, 0) + 1
            ids.setdefault(reason, []).append(task_id)
        if res.rate_limited:
            counts["rate_limited"] = counts.get("rate_limited", 0) + len(res.rate_limited)
        if res.skipped_locked:
            counts["skipped_locked"] = counts.get("skipped_locked", 0) + 1
        if getattr(res, "board", None) and res.respawn_guarded:
            guard_boards.add(res.board)
        memory_pressure = getattr(res, "memory_pressure", None)
        if memory_pressure:
            pressure = memory_pressure
        cpu_pressure = getattr(res, "cpu_pressure", None)
        if cpu_pressure:
            cpu = cpu_pressure
        for task_id, assignee, current in res.skipped_per_profile_capped or []:
            capped += 1
            capped_by[assignee or "(unassigned)"] = capped_by.get(assignee or "(unassigned)", 0) + 1
            if getattr(res, "board", None):
                capped_boards.add(res.board)
        nonspawnable += len(res.skipped_nonspawnable or [])
        for task_id, who in getattr(res, "skipped_parked_profile", None) or []:
            parked += 1
            parked_by[who or "(unknown)"] = parked_by.get(who or "(unknown)", 0) + 1
            if getattr(res, "board", None):
                parked_boards.add(res.board)
        for assignee, configured, effective in getattr(res, "cap_overrides", None) or []:
            cap_overrides.add((assignee, configured, effective))
    parts = [f"{k}={v}" + (f"[{','.join(ids[k])}]" if k in ids else "") for k, v in sorted(counts.items())]
    if pressure:
        parts.append(f"memory_pressure={pressure}")
    if cpu:
        parts.append(f"cpu_pressure={cpu}")
    if guard_boards:
        parts.append(f"respawn_guard_on={'+'.join(sorted(guard_boards))}")
    if capped:
        # Name the top holders so the operator sees WHO is busy without
        # opening the board; per-board attribution follows in the warning.
        top = sorted(capped_by.items(), key=lambda kv: (-kv[1], kv[0]))
        named = ", ".join(f"{name}={n}" for name, n in top[:3])
        where = f" on {'+'.join(sorted(capped_boards))}" if capped_boards else ""
        parts.append(f"per_profile_capped={capped} ({named}{where})")
    if nonspawnable:
        parts.append(f"nonspawnable={nonspawnable}")
    if parked:
        named = ", ".join(f"{name}={n}" for name, n in sorted(parked_by.items(), key=lambda kv: (-kv[1], kv[0])))
        where = f" on {'+'.join(sorted(parked_boards))}" if parked_boards else ""
        parts.append(f"parked={parked} ({named}{where}; unpark: hermes -p <profile> gateway start)")
    if cap_overrides:
        # ``configured`` None = home config set no cap at all ("unset").
        ov = ", ".join(
            f"{a}:{'unset' if c is None else c}->{e}"
            for a, c, e in sorted(cap_overrides,
                                  key=lambda t: (t[0], t[1] is not None, t[1] or 0, t[2]))
        )
        parts.append(f"cap_overridden={ov} (a plugin changed the effective cap in-tick)")
    return ", ".join(parts)


def format_suppression_block(results: Iterable) -> str:
    """Multi-line suppression detail for the stuck warning.

    The single-line summary names the counts; each indented line then
    attributes one board's cap-held rows to the assignees holding them — the
    per-board attribution the host-wide ``bad_ticks`` counter cannot have.
    Returns "" when nothing is held back (warning keeps its old shape).
    """
    results = list(results)
    summary = describe_suppression(results)
    if not summary:
        return ""
    lines = [f" Last tick held back: {summary}."]
    for line in attribute_held(results):
        lines.append("\n  " + line)
    return "".join(lines)


def record_cap_override(result, assignee: Optional[str], configured_cap: Optional[int],
                        effective_cap: int) -> None:
    """Record an in-tick rewrite of the effective per-profile cap.

    An external patch (a monkey-patching plugin) can hand the lane a
    ``per_profile_cap`` that differs from what the home config said
    (``configured_cap``). Legitimate tools exist (cross-board caps, e.g.
    kanban-one-card), but the boot line's configured value then describes
    nothing real — record it so the stuck warning and the dispatch JSON name
    the effective cap instead of lying (t_69607cbc). ``result`` is the tick's
    ``DispatchResult``; kept duck-typed so this module imports nothing from
    the dispatcher package.
    """
    if not assignee or effective_cap == configured_cap:
        return
    entry = (assignee, configured_cap, effective_cap)
    if entry not in result.cap_overrides:
        result.cap_overrides.append(entry)


def _positive_int(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        try:
            n = int(value.strip())
        except ValueError:
            return None
        return n if n > 0 else None
    return None


def dispatch_cap_summary(kanban_cfg, *, home_config_path: str, lane_wrapped: bool) -> list[str]:
    """Human lines naming the effective per-profile cap AND its config source.

    Honesty note (t_69607cbc): the embedded dispatcher reads ``kanban.max_in_progress*``
    ONLY from the home-profile config, read once at boot. Per-profile
    ``kanban:`` blocks (``profiles/<name>/config.yaml``) are never consulted —
    an ``ops`` profile setting ``max_in_progress_per_profile: 4`` there is dead
    config. ``kanban.max_in_flight_per_profile`` has no reader in core at all;
    its only reader on this fleet is the kanban-one-card plugin, which wraps
    the lane dispatcher and rewrites the effective cap in-tick. Without these
    lines an operator triages a phantom "2/4 workers" capacity problem.
    """
    cfg = kanban_cfg if isinstance(kanban_cfg, dict) else {}
    cap = _positive_int(cfg.get("max_in_progress_per_profile"))
    cap_txt = str(cap) if cap is not None else "unset (no per-profile cap)"
    lines = [
        f"kanban.dispatch_caps: effective per-profile cap={cap_txt} — source: "
        f"kanban.max_in_progress_per_profile in {home_config_path} (HOME profile "
        "config only, read once at gateway boot; per-profile kanban blocks in "
        "profiles/*/config.yaml are NEVER consulted)"
    ]
    if lane_wrapped:
        lines.append(
            "kanban.dispatch_caps: the kanban-one-card plugin wraps the "
            "dispatcher — the EFFECTIVE per-profile cap is each profile's own "
            "kanban.max_in_flight_per_profile (default 1, 0 = opt out), "
            "counted across all boards; the cap above is the core default only"
        )
    else:
        lines.append(
            "kanban.dispatch_caps: no cap-override plugin detected on "
            "_dispatch_lane_task — the cap above is the effective cap "
            "(kanban.max_in_flight_per_profile has no reader in core)"
        )
    return lines
