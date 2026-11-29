"""Stores 4 and 5 — clips and wiki pages (files on her TrueNAS mount), + the
curator tombstone that the deletions feed.

Files matching a term are deleted outright (the topic is hers to kill). A deleted
promoted page also loses its ``index.md`` line and gains a ``log.md`` line, so the
wiki's own lint doesn't chase a ghost. Dangling ``[[wikilinks]]`` from SURVIVING
pages are reported, not rewritten — silently editing pages she kept to service a
deletion she asked for is a decision the proof table should show, not hide.

Then the topic goes on the tombstone list: forget removes the past, the tombstone
forbids the future (no curator re-promotion, under any alias).
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from forget_sweep.matcher import TermMatcher
from forget_sweep.proof import (
    STATUS_FAILED,
    STATUS_GONE,
    STATUS_SKIPPED,
    STATUS_UNVERIFIED,
    StoreResult,
)
from forget_sweep.tombstones import TombstoneList

_TEXT_SUFFIXES = {
    ".md",
    ".markdown",
    ".txt",
    ".json",
    ".jsonl",
    ".csv",
    ".html",
    ".yaml",
    ".yml",
}
_LINK_RE = re.compile(r"\[\[([^\]|#]+)")


def _iter_files(roots: list[Path]) -> tuple[list[Path], list[str]]:
    files: list[Path] = []
    unverified: list[str] = []
    for root in roots:
        root = Path(root)
        if not root.exists():
            unverified.append(f"root missing (not swept): {root}")
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules"}]
            for name in filenames:
                files.append(Path(dirpath) / name)
    return files, unverified


def sweep_files_store(
    roots: list[Path],
    matcher: TermMatcher,
    tombstones: TombstoneList,
    *,
    topic: str,
    aliases: tuple[str, ...] = (),
    wiki_meta: Path | None = None,
    dry_run: bool = False,
    store: str = "4.clips",
    tombstone_topic: bool = True,
    configured: bool = True,
) -> StoreResult:
    """One numbered file store: roots = [clips dir] or [wiki pages dir, ...].

    wiki_meta: dir holding index.md/log.md (wiki row only). tombstone_topic: the
    caller runs EXACTLY ONE row with this True — the tombstone is per-sweep, not
    per-store. configured=False (no such dir in the config) yields SKIPPED, which
    fails the overall result unless the operator acknowledges --allow-skip: an
    unscanned store is never reported as a swept one.
    """
    result = StoreResult(store=store)
    if not configured:
        result.status = STATUS_SKIPPED
        result.note(f"no '{store}' dirs in config — not configured for this box")
        return result
    files, unverified = _iter_files(roots)
    result.unverified.extend(unverified)
    if not files and unverified:
        result.status = STATUS_UNVERIFIED
        return result

    matched: list[Path] = []
    unreadable: list[Path] = []
    for path in files:
        if path.suffix.lower() not in _TEXT_SUFFIXES:
            # Binary match is NOT assumed either way — reported as unverifiable content.
            unreadable.append(path)
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            unreadable.append(path)
            continue
        if matcher.matches(path.name) or matcher.matches(text):
            matched.append(path)

    result.deleted["files.matched"] = len(matched)
    if unreadable:
        result.unverified.append(
            f"{len(unreadable)} non-text/unreadable file(s) NOT checked for content: "
            + ", ".join(str(p) for p in unreadable[:10])
            + (" ..." if len(unreadable) > 10 else "")
        )
    if dry_run:
        result.status = STATUS_UNVERIFIED
        result.note(f"dry-run: would delete {len(matched)} file(s)")
        return result

    deleted_pages: list[str] = []
    failures = 0
    for path in matched:
        try:
            path.unlink()
        except OSError as exc:
            failures += 1
            result.failures.append(f"unlink failed {path}: {exc}")
        else:
            if path.parent != path and path.suffix.lower() in (".md", ".markdown"):
                deleted_pages.append(path.name)
    result.deleted["files.deleted"] = len(matched) - failures

    if wiki_meta is not None and deleted_pages:
        _scrub_wiki_index(Path(wiki_meta), deleted_pages, result)

    # Dangling links from survivors -> disclose, never auto-edit.
    dangling: list[str] = []
    survivors = [
        f for f in _iter_files(roots)[0] if f.suffix.lower() in (".md", ".markdown")
    ]
    deleted_stems = {Path(n).stem.lower() for n in deleted_pages}
    for page in survivors:
        try:
            text = page.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for link in _LINK_RE.findall(text):
            if link.strip().lower() in deleted_stems:
                dangling.append(f"{page} -> [[{link.strip()}]]")
    if dangling:
        result.unverified.append(
            f"dangling wikilinks into deleted pages ({len(dangling)}): "
            + "; ".join(dangling[:8])
            + (" ..." if len(dangling) > 8 else "")
        )

    if tombstone_topic:
        stone = tombstones.append(topic, aliases=aliases, note="forget-x sweep")
        result.deleted["tombstones.appended"] = 1
        result.notes.append(f"tombstone: {stone.to_line()}")

    if failures:
        result.status = STATUS_FAILED
    elif unreadable or unverified:
        result.sql_absence = True  # text corpus verified clean; binaries named as gap
        result.status = STATUS_UNVERIFIED
    else:
        result.sql_absence = True
        result.status = STATUS_GONE
    return result


def _scrub_wiki_index(
    wiki_meta: Path, deleted_page_names: list[str], result: StoreResult
) -> None:
    """Drop index.md lines pointing at deleted pages; append a log.md line. Fail-soft:
    the sweep already removed the files; index bookkeeping must never abort it."""
    stems = {Path(n).stem.lower() for n in deleted_page_names}
    index = wiki_meta / "index.md"
    log = wiki_meta / "log.md"
    try:
        if index.exists():
            lines = index.read_text(encoding="utf-8").splitlines()
            kept = [
                ln
                for ln in lines
                if not any(
                    f"[[{s}" in ln.lower()
                    or f"({s}" in ln.lower()
                    or f"/{s}.md" in ln.lower()
                    for s in stems
                )
            ]
            if len(kept) != len(lines):
                index.write_text("\n".join(kept) + "\n", encoding="utf-8")
                result.deleted["wiki.index_lines"] = len(lines) - len(kept)
    except OSError as exc:
        result.failures.append(f"index.md scrub failed: {exc}")
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%SZ", time.gmtime())
        # Page TITLES are redacted on purpose: page names derive from the forgotten
        # topic, and a deletion log that quotes the topic would undo the sweep. The
        # tombstone list is the one sanctioned place where the topic still appears.
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(
                f"- {stamp} forget-x: deleted {len(deleted_page_names)} page(s) "
                "(titles redacted — see the curator tombstone list)\n"
            )
    except OSError as exc:
        result.failures.append(f"log.md append failed: {exc}")
