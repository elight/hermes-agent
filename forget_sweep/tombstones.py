"""Curator tombstones: a forgotten topic is never re-promoted.

Machine truth is the JSONL (one tombstone per line); the Markdown file next to it is
rendered from the JSONL for humans. The nightly curator's promotion step MUST gate
through :func:`promotion_verdict` (CLI: ``python -m forget_sweep curator-check``):
a candidate clip whose body, filename, or any tombstone alias matches a tombstoned
topic is DENIED — the clip stays clipped, it is simply never promoted to a wiki page.

A tombstone records the topic as it was forgotten (term, aliases the user gave,
timestamp). Tombstones are append-only: un-forgetting is a new decision, not an edit.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from forget_sweep.matcher import TermMatcher

JSONL_NAME = "tombstones.jsonl"
MD_NAME = "tombstones.md"


@dataclass(frozen=True)
class Tombstone:
    topic: str
    aliases: tuple[str, ...] = ()
    forgotten_at: float = 0.0
    note: str = ""

    def to_line(self) -> str:
        return json.dumps(
            {
                "topic": self.topic,
                "aliases": list(self.aliases),
                "forgotten_at": self.forgotten_at,
                "note": self.note,
            },
            sort_keys=True,
        )

    @staticmethod
    def from_line(line: str) -> Tombstone:
        raw = json.loads(line)
        return Tombstone(
            topic=str(raw["topic"]),
            aliases=tuple(str(a) for a in raw.get("aliases", ())),
            forgotten_at=float(raw.get("forgotten_at", 0.0)),
            note=str(raw.get("note", "")),
        )


class TombstoneList:
    """Append-only tombstone store over ``<dir>/tombstones.jsonl``."""

    def __init__(self, directory: Path) -> None:
        self.dir = Path(directory)
        self.jsonl = self.dir / JSONL_NAME
        self.md = self.dir / MD_NAME

    def load(self) -> list[Tombstone]:
        if not self.jsonl.exists():
            return []
        out: list[Tombstone] = []
        for lineno, line in enumerate(
            self.jsonl.read_text(encoding="utf-8").splitlines(), 1
        ):
            if not line.strip():
                continue
            try:
                out.append(Tombstone.from_line(line))
            except (ValueError, KeyError, TypeError) as exc:
                # A corrupt line must not blind the gate: fail closed by refusing to load.
                raise ValueError(
                    f"{self.jsonl}:{lineno}: unreadable tombstone line: {exc}"
                ) from exc
        return out

    def append(
        self, topic: str, *, aliases: tuple[str, ...] = (), note: str = ""
    ) -> Tombstone:
        existing = {t.topic.lower() for t in self.load()}
        stone = Tombstone(
            topic=topic.strip(),
            aliases=tuple(a.strip() for a in aliases if a and a.strip()),
            forgotten_at=time.time(),
            note=note,
        )
        self.dir.mkdir(parents=True, exist_ok=True)
        if stone.topic.lower() in existing:
            self._render_md()  # refresh human view even when the topic was already dead
            return stone
        with open(self.jsonl, "a", encoding="utf-8") as fh:
            fh.write(stone.to_line() + "\n")
        self._render_md()
        return stone

    def contains(self, topic: str) -> Tombstone | None:
        want = topic.strip().lower()
        for t in self.load():
            if t.topic.lower() == want or any(a.lower() == want for a in t.aliases):
                return t
        return None

    def _render_md(self) -> None:
        stones = self.load()
        lines = [
            "# Curator tombstones",
            "",
            "Topics the owner has forgotten. The nightly curator MUST consult this list",
            "(or better: gate every promotion through `python -m forget_sweep curator-check`).",
            "A tombstoned topic is never re-promoted to a wiki page, in any phrasing,",
            "under any alias. Machine truth is tombstones.jsonl; this file is rendered.",
            "",
        ]
        for t in stones:
            stamp = (
                time.strftime("%Y-%m-%d", time.gmtime(t.forgotten_at))
                if t.forgotten_at
                else "?"
            )
            aliases = f" (aliases: {', '.join(t.aliases)})" if t.aliases else ""
            lines.append(
                f"- **{t.topic}**{aliases} — forgotten {stamp}"
                + (f" — {t.note}" if t.note else "")
            )
        if not stones:
            lines.append("- (none)")
        self.md.write_text("\n".join(lines) + "\n", encoding="utf-8")


@dataclass
class Verdict:
    allowed: bool
    reason: str = ""
    matched: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "reason": self.reason, "matched": self.matched}


def promotion_verdict(
    stones: TombstoneList,
    *,
    candidate_path: Path | None = None,
    candidate_text: str | None = None,
) -> Verdict:
    """Gate one promotion candidate against every tombstone (topic + aliases).

    DENY on any term hit in the candidate text OR filename. An unreadable candidate
    is DENIED too — a promotion we cannot check is a promotion that does not happen.
    """
    loaded = stones.load()
    if not loaded:
        return Verdict(allowed=True)
    text_parts: list[str] = []
    if candidate_text is not None:
        text_parts.append(candidate_text)
    if candidate_path is not None:
        path = Path(candidate_path)
        text_parts.append(path.name)
        if candidate_text is None:
            try:
                text_parts.append(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                return Verdict(allowed=False, reason=f"candidate unreadable: {path}")
    haystack = "\n".join(text_parts)
    terms: list[str] = []
    for t in loaded:
        terms.extend((t.topic, *t.aliases))
    matcher = TermMatcher(tuple(terms))
    hits = matcher.matched_terms(haystack)
    if hits:
        return Verdict(
            allowed=False,
            reason="topic is tombstoned; the owner forgot it — clips may exist, pages may not",
            matched=hits,
        )
    return Verdict(allowed=True)
