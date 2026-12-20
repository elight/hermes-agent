"""Skill-library rot gate: dangling links, orphan files, and hard size caps.

Filed by card t_5d5d0089 after an audit found SKILL.md files pointing at
``references/`` bodies that no longer exist (lessons lost to old trims) and
reference files sitting on disk that no SKILL.md ever mentions (orphans die
silent). The write-time validator (``skill_manager_tool``) refuses oversized
writes but nothing ever walked the fleet afterwards, so rot accumulated.

What it checks, per skill:

* ``over-hard-cap`` / ``near-hard-cap`` — SKILL.md full-file length vs
  ``MAX_SKILL_CONTENT_CHARS`` (the exact measure ``_validate_content_size``
  uses: whole file decoded utf-8-sig, frontmatter included).
* ``dangling-reference`` — a ``references/``/``templates/``/``assets/`` path
  named in SKILL.md that does not exist locally **and** cannot be resolved as
  a cross-skill pointer. Cross-skill forms understood:
  ``see the `owner-skill` skill, `references/x.md```, the trailing
  ``in `owner-skill``` variant, and ``skill_view(name='owner', ...)` calls.
* ``orphan-file`` — a file under ``references/`` or ``templates/`` that neither
  SKILL.md nor any SKILL.md-reachable ``.md`` mentions by basename.
* ``oversized-file`` / ``file-too-large`` — the same two caps applied to every
  supporting file (chars for text files, bytes for everything), so a split
  that cures SKILL.md by parking 110K chars in one reference is caught.

Deliberate exclusions (false-positive doctrine from the audit):

* ``scripts/`` mentions are out of scope entirely: prose like
  ``run `scripts/run_tests.sh``` names a product-repo path, not the skill
  dir, and no local signal separates the two. ``tools/skill_linter.py``
  excludes ``scripts/`` from its dangling check for the same reason.
* Paths carrying a directory prefix (``shared-scripts/x.py``,
  ``skills/foo/references/y.md``, ``~/.hermes/scripts/z.py``) are not
  skill-local links — the token must start bare at a word boundary.
* A line may opt out with an inline ``<!-- rot-gate:ignore -->`` comment.

Baseline ratchet: findings listed in the JSON baseline (skill+rule+path) are
suppressed and only reported in the count, so the gate can go green on a
legacy fleet and then fail on anything new. Regenerate with
``--write-baseline`` after clearing findings.

Usage:
    python3 tools/skill_rot_gate.py                     # auto-discover ~/.hermes trees
    python3 tools/skill_rot_gate.py --root <dir> ...    # explicit roots
    python3 tools/skill_rot_gate.py --json
    python3 tools/skill_rot_gate.py --write-baseline

Exit code 1 when any new fatal finding survives the baseline.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

# Mirror tools/skill_manager_tool.py — keep in lockstep with the wall it guards.
MAX_SKILL_CONTENT_CHARS = 100_000        # skill_manager_tool.py:108
MAX_SKILL_FILE_BYTES = 1_048_576         # skill_manager_tool.py:109
NEAR_CAP_CHARS = 95_000                  # warning line: trims have ~5k of room left

SKILL_LOCAL_PREFIXES = ("references", "templates", "assets", "scripts")
ORPHAN_SCOPED_PREFIXES = ("references", "templates")  # scripts are exempt by doctrine
TEXT_SUFFIXES = {".md", ".txt", ".py", ".sh", ".bash", ".yaml", ".yml",
                 ".json", ".toml", ".tsv", ".csv", ".r", ".sql", ".typ"}

FATAL_RULES = {"dangling-reference", "orphan-file", "over-hard-cap",
               "oversized-file", "file-too-large"}

# Bare skill-local link: prefix/segment..., word-start anchored so any leading
# path component (shared-scripts/, skills/x/, ~/.hermes/scripts/) disqualifies it.
_LINK_RE = re.compile(
    r"(?<![\w./@-])(references|templates|scripts|assets)/"
    r"([A-Za-z0-9._-][A-Za-z0-9._/-]*)")
# A backticked identifier that could be a skill name (skill name charset).
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
# For the trailing '... in `owner`' order: the path's own closing backtick
# breaks naive pairing, so anchor on a token boundary before the name's backtick.
_AFTER_NAME_RE = re.compile(r"(?:^|[\s(\[|])`([a-z0-9][a-z0-9_-]{1,63})`")
_NAME_KWARG_RE = re.compile(r"""(?:name|skill)\s*=\s*['"]([a-z0-9][a-z0-9_-]*)['"]""")
# skill_view('owner-skill', file_path=...) — the name arrives as the first
# positional string argument, not a kwarg (measured in ops catsdb-write SKILL.md).
_NAME_POSITIONAL_RE = re.compile(r"""skill_view\(\s*['"]([a-z0-9][a-z0-9_-]*)['"]""")
_IGNORE_MARKER = "rot-gate:ignore"


@dataclass
class RuleFinding:
    rule: str
    skill: str          # skill directory name
    path: str           # skill-relative path the finding is about
    message: str
    fatal: bool = True
    skill_dir: Path = field(default=Path("."), repr=False)

    def key(self) -> tuple[str, str, str]:
        return (self.skill, self.rule, self.path)


def discover_skill_dirs(roots: Iterable[Path]) -> list[Path]:
    """Every directory under the roots that holds a SKILL.md, skipping dot-dirs."""
    found: list[Path] = []
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for skill_md in sorted(root.rglob("SKILL.md")):
            rel_parts = skill_md.relative_to(root).parts
            if any(part.startswith(".") or part == "node_modules" for part in rel_parts):
                continue
            found.append(skill_md.parent)
    return found


def build_registry(skill_dirs: Sequence[Path]) -> dict[str, list[Path]]:
    """skill name -> every directory providing it (profile copies allowed)."""
    registry: dict[str, list[Path]] = {}
    for d in skill_dirs:
        registry.setdefault(d.name, []).append(d)
    return registry


def _named_owner(text: str, start: int, end: int,
                 registry: dict[str, list[Path]]) -> str | None:
    """Skill name the prose attaches to the match: nearest backticked name in a
    window before it (or just after, for the 'see `references/x.md` in `skill`'
    order), or a name=/skill= kwarg in the before-window."""
    before = text[max(0, start - 140):start]
    positional = _NAME_POSITIONAL_RE.findall(before[-80:])
    if positional and positional[-1] in registry:
        return positional[-1]
    kwargs = _NAME_KWARG_RE.findall(before[-80:])
    if kwargs:
        return kwargs[-1] if kwargs[-1] in registry else None
    tokens = [t for t in _BACKTICK_RE.findall(before)
              if _SKILL_NAME_RE.match(t) and "/" not in t]
    if tokens and tokens[-1] in registry:
        return tokens[-1]
    after = text[end:end + 80]
    m2 = _AFTER_NAME_RE.search(after)
    if m2 and m2.group(1) in registry:
        return m2.group(1)
    return None


def _mentions(rel: str, text: str) -> bool:
    return rel in text


def _reachable_files(skill_dir: Path, skill_md_text: str) -> set[str]:
    """Skill-relative paths mentioned by SKILL.md or by any mentioned .md
    (transitively). Used for the orphan direction."""
    texts: dict[str, str] = {}
    for sub in ORPHAN_SCOPED_PREFIXES:
        base = skill_dir / sub
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file():
                try:
                    texts[str(p.relative_to(skill_dir))] = p.read_text(
                        encoding="utf-8", errors="ignore")
                except OSError:
                    texts[str(p.relative_to(skill_dir))] = ""
    reachable: set[str] = set()
    queue = [rel for rel in texts if _mentions(Path(rel).name, skill_md_text)]
    while queue:
        rel = queue.pop()
        if rel in reachable:
            continue
        reachable.add(rel)
        body = texts.get(rel, "")
        if Path(rel).suffix != ".md":
            continue
        for other in texts:
            if other not in reachable and _mentions(Path(other).name, body):
                queue.append(other)
    return reachable


def check_skill(skill_dir: Path, registry: dict[str, list[Path]]) -> list[RuleFinding]:
    skill_dir = Path(skill_dir)
    text = (skill_dir / "SKILL.md").read_text(encoding="utf-8-sig", errors="ignore")
    name = skill_dir.name
    return (_size_findings(name, text)
            + _dangling_findings(skill_dir, name, text, registry)
            + _orphan_findings(skill_dir, name, text)
            + _support_file_findings(skill_dir, name))


def _size_findings(name: str, text: str) -> list[RuleFinding]:
    # SKILL.md size against the wall the manager enforces (full file, chars).
    if len(text) > MAX_SKILL_CONTENT_CHARS:
        return [RuleFinding(
            "over-hard-cap", name, "SKILL.md",
            f"SKILL.md is {len(text):,} chars, over the {MAX_SKILL_CONTENT_CHARS:,} "
            "cap every skill_manage write enforces — even one-line patches refuse. "
            "Split topic depth into references/<topic>.md.")]
    if len(text) > NEAR_CAP_CHARS:
        return [RuleFinding(
            "near-hard-cap", name, "SKILL.md",
            f"SKILL.md is {len(text):,} chars; {MAX_SKILL_CONTENT_CHARS - len(text):,} "
            "of headroom left before writes refuse. Trim or split before it walls.",
            fatal=False)]
    return []


def _dangling_findings(skill_dir: Path, name: str, text: str,
                       registry: dict[str, list[Path]]) -> list[RuleFinding]:
    findings: list[RuleFinding] = []

    def line_of(pos: int) -> str:
        start = text.rfind("\n", 0, pos) + 1
        end = text.find("\n", pos)
        return text[start:end if end != -1 else len(text)]

    seen: set[str] = set()
    for m in _LINK_RE.finditer(text):
        prefix, tail = m.group(1), m.group(2)
        rel = f"{prefix}/{tail}".rstrip(".")
        if (rel in seen or "*" in rel or "{" in rel
                or rel.endswith("/") or not re.search(r"[A-Za-z0-9]", rel.rsplit("/", 1)[-1])):
            continue  # dupes, placeholders, globs, bare dirs, sentence-ending "references/."
        seen.add(rel)
        if _IGNORE_MARKER in line_of(m.start()):
            continue
        if prefix == "scripts":
            continue  # out of scope: repo-path ambiguity, see module docstring
        if (skill_dir / rel).exists():
            continue
        owner = _named_owner(text, m.start(), m.end(), registry)
        if owner is None:
            findings.append(RuleFinding(
                "dangling-reference", name, rel,
                f"SKILL.md names '{rel}' but the file is not in the skill "
                "directory and no owning skill is named nearby.", skill_dir=skill_dir))
        elif any((d / rel).exists() for d in registry[owner]):
            continue  # resolvable cross-skill pointer
        else:
            findings.append(RuleFinding(
                "dangling-reference", name, rel,
                f"cross-skill pointer to `{owner}` names '{rel}' but no copy of "
                f"`{owner}` has that file.", skill_dir=skill_dir))
    return findings


def _orphan_findings(skill_dir: Path, name: str, text: str) -> list[RuleFinding]:
    # Orphans: supporting files nothing reachable mentions.
    findings: list[RuleFinding] = []
    reachable = _reachable_files(skill_dir, text)
    for sub in ORPHAN_SCOPED_PREFIXES:
        base = skill_dir / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rel = str(p.relative_to(skill_dir))
            if rel in reachable:
                continue
            findings.append(RuleFinding(
                "orphan-file", name, rel,
                f"'{rel}' exists on disk but no SKILL.md or reachable reference "
                "mentions it — invisible to every future reader of this skill.",
                skill_dir=skill_dir))
    return findings


def _support_file_findings(skill_dir: Path, name: str) -> list[RuleFinding]:
    # Supporting files against the same caps (chars for text, bytes for all).
    findings: list[RuleFinding] = []
    for sub in SKILL_LOCAL_PREFIXES:
        base = skill_dir / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rel = str(p.relative_to(skill_dir))
            size = p.stat().st_size
            if size > MAX_SKILL_FILE_BYTES:
                findings.append(RuleFinding(
                    "file-too-large", name, rel,
                    f"'{rel}' is {size:,} bytes, over the {MAX_SKILL_FILE_BYTES:,} "
                    "per-file byte cap skill_manage enforces.", skill_dir=skill_dir))
            if p.suffix.lower() in TEXT_SUFFIXES:
                try:
                    chars = len(p.read_text(encoding="utf-8-sig", errors="ignore"))
                except OSError:
                    continue
                if chars > MAX_SKILL_CONTENT_CHARS:
                    findings.append(RuleFinding(
                        "oversized-file", name, rel,
                        f"'{rel}' is {chars:,} chars, over the {MAX_SKILL_CONTENT_CHARS:,} "
                        "per-file cap — a split that parks a whole wall into one "
                        "reference just trades one refusal for another.",
                        skill_dir=skill_dir))
    return findings


def run_gate(roots: Sequence[Path], baseline: Iterable[dict] = (),
             ) -> tuple[list[RuleFinding], list[RuleFinding]]:
    base_keys = {(e["skill"], e["rule"], e["path"]) for e in baseline}
    dirs = discover_skill_dirs(roots)
    registry = build_registry(dirs)
    fresh: list[RuleFinding] = []
    suppressed: list[RuleFinding] = []
    for d in dirs:
        for f in check_skill(d, registry):
            if not f.fatal:
                continue  # warnings are reported by check_skill callers, never gated
            (suppressed if f.key() in base_keys else fresh).append(f)
    return fresh, suppressed


def _default_roots() -> list[Path]:
    """Whole-box default. A worker session's HERMES_HOME usually points at one
    profile dir; the gate guards the whole fleet, so widen to the ~/.hermes
    base (its skills/, shared-skills/, and every profile) and always include
    $HERMES_HOME/skills in case it lives outside the base."""
    import os
    base = Path.home() / ".hermes"  # health: allow HX001 -- fleet scan spans the whole
    # install base incl. the profiles root, deliberately not one profile's home
    env = os.environ.get("HERMES_HOME")
    if env and (Path(env) / "profiles").is_dir():
        base = Path(env)
    roots = [base / "skills", base / "shared-skills"]
    if (base / "profiles").is_dir():
        roots += sorted((base / "profiles").glob("*/skills"))
    if env:
        profile_skills = Path(env) / "skills"
        if profile_skills.is_dir() and profile_skills not in roots:
            roots.append(profile_skills)
    return [r for r in roots if r.is_dir()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Skill-library rot gate: dangling links, orphan files, hard size caps.")
    ap.add_argument("--root", action="append", type=Path,
                    help="directory tree to scan (repeatable); default: ~/.hermes "
                         "skills, shared-skills, and every profile's skills")
    ap.add_argument("--baseline", type=Path,
                    default=Path(__file__).with_name("skill_rot_baseline.json"))
    ap.add_argument("--write-baseline", action="store_true",
                    help="write current findings to the baseline and exit 0")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)

    roots = args.root or _default_roots()
    baseline = []
    if args.baseline.is_file():
        baseline = json.loads(args.baseline.read_text(encoding="utf-8-sig")).get("findings", [])
    fresh, suppressed = run_gate(roots, baseline)

    if args.write_baseline:
        payload = {"findings": [
            {"skill": f.skill, "rule": f.rule, "path": f.path,
             "reason": "TODO triage (tools/skill_rot_gate.py --write-baseline)"}
            for f in fresh]}
        args.baseline.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {len(fresh)} baseline findings to {args.baseline}")
        return 0

    if args.json:
        print(json.dumps({
            "roots": [str(r) for r in roots],
            "skills_scanned": len(discover_skill_dirs(roots)),
            "findings": [{"skill": f.skill, "rule": f.rule, "path": f.path,
                          "message": f.message} for f in fresh],
            "baseline_suppressed": len(suppressed)}, indent=2))
    else:
        dirs = discover_skill_dirs(roots)
        print(f"skill rot gate: scanned {len(dirs)} skills across {len(roots)} roots")
        for f in fresh:
            print(f"  [{f.rule}] {f.skill}: {f.message}")
        print(f"new fatal findings: {len(fresh)}  "
              f"(baseline-suppressed: {len(suppressed)})")
    return 1 if fresh else 0


if __name__ == "__main__":
    sys.exit(main())
