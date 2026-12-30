"""Topic-term matching — the exact-match strategy, documented.

The matcher answers one question: does this decoded text mention a topic term?

Strategy (deliberate, because a false negative is a disclosed gap while a silent
false positive is a destroyed life):
  * Matching is CASE-INSENSITIVE substring search for each term, on decoded text.
  * Substring (not word-boundary): ``forget docker`` must also catch ``docker-compose``
    and ``Dockers`` — over-deletion is recoverable (the topic is gone, which is what
    she asked for), under-deletion is not.
  * Multi-word terms match as whole phrases (the user typed them together).
  * Binary/undecodable content does NOT match — it is reported as UNVERIFIED in the
    proof table instead, so "we couldn't look" never reads as "it wasn't there".
  * Terms are matched against raw bytes too (byte-level grep), where case folding is
    off by default: the byte gate asks "can this exact token still be read in the
    file", and a case-variant found there is reported for a human, not auto-deleted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class TermMatcher:
    """Case-insensitive phrase matcher over decoded text."""

    terms: tuple[str, ...]
    _pattern: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        cleaned = tuple(t.strip() for t in self.terms if t and t.strip())
        if not cleaned:
            raise ValueError("TermMatcher needs at least one non-empty term")
        object.__setattr__(self, "terms", cleaned)
        object.__setattr__(
            self,
            "_pattern",
            re.compile("|".join(re.escape(t) for t in cleaned), re.IGNORECASE),
        )

    def matches(self, text: str) -> bool:
        return bool(self._pattern.search(text))

    def matched_terms(self, text: str) -> list[str]:
        """Terms present in *text*, deduped, first-seen order."""
        seen: dict[str, None] = {}
        by_lower = {t.lower(): t for t in self.terms}
        for m in self._pattern.finditer(text):
            canon = by_lower[m.group(0).lower()]
            seen.setdefault(canon, None)
        return list(seen)

    def byte_patterns(self) -> list[bytes]:
        """Byte-level patterns for the raw grep gate: each term, plus a
        case-variant-tolerant scan implemented by the caller using lower()-ed haystack."""
        return [t.encode("utf-8", "surrogatepass") for t in self.terms]
