"""A5 guard (t_7c11d475): every in-memory history mutation in ``tui_gateway`` pairs with a
``history_version`` bump.

The resume wire-message cache keys on ``history_version`` (PE comment 7771 constraint A), so a
mutation site that forgets the bump would serve a stale transcript. The bump is the invalidation
signal; this guard makes a future site that forgets it fail CI. Red at base: the deferred hydration
(``session_registry._schedule_resume_hydration``) installed the transcript without a bump until this
card added one.

Scope is the REASSIGNMENT surface (``session["history"] = …``, the tuple assign, and
``session.update(history=…)``) plus the in-place subscript forms (``session["history"].append(...)``,
``del session["history"][...]``) — the personality-switch append shape. One documented blind spot:
the model-switch marker in ``server.py`` reaches the list through a ``session.setdefault("history",
[])`` LOCAL and mutates the local slice; catching that shape needs intra-procedural dataflow, which
is over-engineering for a guard. That site bumps inside its own ``history_lock`` block (verified by
hand and pinned by the resume cache tests' DB-fingerprint leg).
"""

import ast
import pathlib

import pytest

_TUI_GATEWAY = pathlib.Path(__file__).resolve().parents[2] / "tui_gateway"
# A bump may sit a few lines below its mutation (comments, a guard between). 12 covers the current
# sites (reassignments bump on the next line; hydration bumps a few lines down) without swallowing a
# genuinely missing bump.
_BUMP_WINDOW = 12
# List/dict methods that mutate ``session["history"]`` in place (the personality-switch append shape).
_MUTATING_METHODS = frozenset({"append", "extend", "clear", "pop", "remove", "insert", "sort", "reverse"})


def _history_mutations(tree: ast.AST) -> list[int]:
    """Line numbers of every ``session["history"]`` reassignment / ``session.update(history=…)``."""
    lines: list[int] = []

    def _is_history_subscript(node, name: str) -> bool:
        return (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id == "session" and isinstance(node.slice, ast.Constant)
                and node.slice.value == name)

    def _is_history_target(node) -> bool:
        """``session["history"]`` itself, or a subscript INTO it (``session["history"][i] = x``)."""
        return _is_history_subscript(node, "history") or (
            isinstance(node, ast.Subscript) and _is_history_subscript(node.value, "history"))

    class _Visitor(ast.NodeVisitor):
        def visit_Assign(self, node):
            targets = node.targets
            for target in targets:
                members = target.elts if isinstance(target, ast.Tuple) else [target]
                for member in members:
                    if _is_history_target(member):
                        lines.append(node.lineno)
            self.generic_visit(node)

        def visit_Call(self, node):
            func = node.func
            # In-place mutation THROUGH the subscript: session["history"].append(...) — the
            # personality-switch shape (agent_callbacks). func.value is the history subscript.
            if (isinstance(func, ast.Attribute) and func.attr in _MUTATING_METHODS
                    and _is_history_subscript(func.value, "history")):
                lines.append(node.lineno)
            if (isinstance(func, ast.Attribute) and func.attr == "update"
                    and isinstance(func.value, ast.Name) and func.value.id == "session"):
                if any(kw.arg == "history" for kw in node.keywords if kw.arg):
                    lines.append(node.lineno)
            self.generic_visit(node)

        def visit_Delete(self, node):
            # del session["history"] / del session["history"][i] — both mutate the surface.
            for target in node.targets:
                if _is_history_target(target):
                    lines.append(target.lineno)
            self.generic_visit(node)

    _Visitor().visit(tree)
    return lines


def _history_version_bumps(tree: ast.AST) -> list[int]:
    """Line numbers of every ``session["history_version"]`` assignment."""

    def _is_version_subscript(node) -> bool:
        return (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
                and node.value.id == "session" and isinstance(node.slice, ast.Constant)
                and node.slice.value == "history_version")

    lines: list[int] = []

    class _Visitor(ast.NodeVisitor):
        def visit_Assign(self, node):
            targets = node.targets
            for target in targets:
                members = target.elts if isinstance(target, ast.Tuple) else [target]
                if any(_is_version_subscript(member) for member in members):
                    lines.append(node.lineno)
            self.generic_visit(node)

        def visit_Call(self, node):
            func = node.func
            if (isinstance(func, ast.Attribute) and func.attr == "update"
                    and isinstance(func.value, ast.Name) and func.value.id == "session"):
                if any(kw.arg == "history_version" for kw in node.keywords if kw.arg):
                    lines.append(node.lineno)
            self.generic_visit(node)

    _Visitor().visit(tree)
    return lines


def test_every_history_mutation_bumps_history_version():
    offenders: list[str] = []
    scanned = 0
    for path in sorted(_TUI_GATEWAY.glob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        mutations = _history_mutations(tree)
        if not mutations:
            continue
        scanned += 1
        bumps = _history_version_bumps(tree)
        for line in mutations:
            if not any(line <= bump <= line + _BUMP_WINDOW for bump in bumps):
                offenders.append(f"{path.name}:{line}")
    assert scanned, "the guard found no history mutations — the scan is broken, not the tree"
    assert not offenders, (
        "history mutated without a history_version bump within "
        f"{_BUMP_WINDOW} lines (the resume cache keys on the bump, so this serves stale): {offenders}"
    )


@pytest.mark.parametrize("source,expected", [
    ('session["history"] = x\nsession["history_version"] = v + 1\n', True),
    ('session.update(history=x)\nsession["history_version"] = v + 1\n', True),
    ('session["history"], session["history_version"] = after, v + 1\n', True),
    ('session["history"].append(x)\nsession["history_version"] = v + 1\n', True),
    ('session["history"] = x\n', False),  # the regression this guard exists to catch
    ('session["history"].append(x)\n', False),  # in-place append without a bump: same regression
    ('del session["history"][0]\nsession["history_version"] = v + 1\n', True),
])
def test_guard_detects_a_missing_bump(source, expected):
    tree = ast.parse(source)
    mutations = _history_mutations(tree)
    bumps = _history_version_bumps(tree)
    covered = any(1 <= b <= 1 + _BUMP_WINDOW for b in bumps) if mutations else True
    assert bool(mutations) is True  # the scan must see the mutation
    assert covered is expected