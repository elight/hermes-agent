"""Cross-process cache for plugin declarations, keyed by tree stat signatures.

PM recomputes the venv expected stamp on every currency probe, and every
managed worker spawn runs that probe in a fresh nested interpreter (measured
2026-12-05: 11.4 s, dominated by re-reading ~126 plugin declaration trees).
A declaration is a pure function of the plugin directory's bytes, so it can
be reused across processes. Entries are validated against a signature built
from ``lstat`` of the directory tree — the cheapest filesystem observation
that notices content edits, replacements, additions, removals and symlink
target changes. The signature deliberately over-watches (it covers files the
declaration never opens); over-watching costs a re-read, while under-watching
would serve a stale declaration, which is the only unacceptable direction.

The cache never invents a declaration: any signature doubt, unreadable tree,
unserializable value, malformed cache file or failed write falls back to
computing (or re-writing the file), exactly like no cache existed.
"""
from __future__ import annotations

from dataclasses import fields, is_dataclass
import hashlib
import json
import os
from pathlib import Path

CACHE_FILE_NAME = "plugin-declarations.json"
MEMORY_LIMIT = 4096
# A member tree bigger than this is not carrying a declaration: it carries
# runtime state or vendored payloads. Walking such a tree on every launch
# would cost more than the declaration read it protects (which only ever
# opens a manifest and a pyproject), so oversized trees are never cached.
MAX_TREE_ENTRIES = 2048

_memory: dict[str, dict] | None = None  # key -> {"sig": str, "json": str}
_source_stamp: str | None = None


def _encode(value):
    """JSON-ready form: tuples and Paths keep their identity under a private tag."""
    if isinstance(value, Path):
        return {"__p__": str(value)}
    if isinstance(value, tuple):
        return {"__t__": [_encode(item) for item in value]}
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if isinstance(value, dict):
        return {key: _encode(item) for key, item in value.items()}
    return value


def _decode(value):
    if isinstance(value, dict):
        if set(value) == {"__p__"}:
            return Path(value["__p__"])
        if set(value) == {"__t__"}:
            return tuple(_decode(item) for item in value["__t__"])
        return {key: _decode(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode(item) for item in value]
    return value


def _store_root() -> Path:
    from pm import paths

    return paths.writable_store_root()


def _cache_file() -> Path:
    return _store_root() / CACHE_FILE_NAME


def _source_identity() -> str:
    """Invalidate every entry when the reading code itself changed.

    A self-update can alter declaration semantics while plugin directories
    stay byte-identical, so the cache is namespaced by the hash of the modules
    whose behaviour it shortcuts.
    """
    global _source_stamp
    if _source_stamp is None:
        digest = hashlib.sha256()
        from pm import plugin_declarations

        root = Path(plugin_declarations.__file__).resolve().parent.parent
        sources = [root / "pm" / "plugin_declarations.py", root / "hermes_cli" / "agent_plugins.py"]
        for source in sources:
            try:
                digest.update(source.read_bytes())
            except OSError:
                digest.update(b"unreadable-source")
        _source_stamp = digest.hexdigest()[:16]
    return _source_stamp


def _signature(plugin_dir: Path) -> str | None:
    """Hash identity + stat fields of every tree entry, or None on any doubt."""
    import stat as stat_module

    from pm.workspace import _member_ignored

    digest = hashlib.sha256()
    try:
        root = os.stat(plugin_dir)
    except OSError:
        return None
    digest.update(f"root\0{root.st_dev}\0{root.st_ino}\0{root.st_size}"
                  f"\0{root.st_mtime_ns}\0{root.st_ctime_ns}".encode())
    seen = 0
    try:
        for directory, dirnames, filenames in os.walk(plugin_dir, followlinks=False):
            dirnames[:] = sorted(set(dirnames) - set(_member_ignored(directory, dirnames)))
            relative = os.path.relpath(directory, plugin_dir)
            for name in sorted(set(filenames) - set(_member_ignored(directory, filenames))):
                seen += 1
                if seen > MAX_TREE_ENTRIES:
                    return None  # Too big to be a declaration; never cache it.
                path = os.path.join(directory, name)
                entry = os.lstat(path)
                digest.update(f"{relative}\0{name}\0{entry.st_mode}\0{entry.st_size}"
                              f"\0{entry.st_mtime_ns}\0{entry.st_ctime_ns}".encode())
                if stat_module.S_ISLNK(entry.st_mode):
                    try:
                        target = os.stat(path)
                    except OSError:
                        target = None
                    if target is None:
                        digest.update(b"\0broken")
                    else:
                        digest.update(f"\0{target.st_dev}\0{target.st_ino}\0{target.st_size}"
                                      f"\0{target.st_mtime_ns}\0{target.st_ctime_ns}".encode())
    except OSError:
        return None
    return digest.hexdigest()


def _load() -> dict:
    global _memory
    if _memory is None:
        _memory = {}
        try:
            document = json.loads(_cache_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return _memory
        if (isinstance(document, dict) and document.get("version") == 1
                and document.get("source") == _source_identity()
                and isinstance(document.get("entries"), dict)):
            for key, entry in document["entries"].items():
                if (isinstance(key, str) and isinstance(entry, dict)
                        and isinstance(entry.get("sig"), str) and isinstance(entry.get("json"), str)):
                    _memory[key] = entry
    return _memory


def _persist() -> None:
    assert _memory is not None
    entries = _memory
    if len(entries) > MEMORY_LIMIT:
        entries = dict(list(entries.items())[-MEMORY_LIMIT:])
        _memory.clear()
        _memory.update(entries)
    payload = json.dumps({"version": 1, "source": _source_identity(), "entries": entries})
    target = _cache_file()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, target)
    except OSError:
        return  # A read-only store only means the next process recomputes.


def get(plugin_dir: Path, declaration_type):
    """Return a cached declaration for this directory, or None.

    The declaration is rebuilt from serialized JSON on every hit, so callers
    keep their freedom to mutate the returned manifest dict.
    """
    signature = _signature(plugin_dir)
    if signature is None:
        return None
    entry = _load().get(str(plugin_dir))
    if entry is None or entry["sig"] != signature:
        return None
    try:
        values = _decode(json.loads(entry["json"]))
        if not isinstance(values, dict):
            return None
        rebuilt = declaration_type(**values)
    except (TypeError, ValueError):
        return None
    return rebuilt


def _not_round_trip_safe(value) -> bool:
    """True if the JSON model cannot hold this structure unchanged.

    JSON turns integer-like object keys into strings, so a YAML manifest with
    e.g. ``1: true`` would come back with a ``"1"`` key. Anything but plain
    string keys is refused a cache row and simply recomputed each time.
    """
    if isinstance(value, dict):
        return any(not isinstance(key, str) or key in ("__p__", "__t__")
                   or _not_round_trip_safe(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_not_round_trip_safe(item) for item in value)
    return False


def put(plugin_dir: Path, declaration) -> None:
    """Store a freshly computed declaration; silently skip unserializable ones."""
    if not is_dataclass(declaration):
        return
    signature = _signature(plugin_dir)
    if signature is None:
        return
    payload = {field.name: getattr(declaration, field.name) for field in fields(declaration)}
    if _not_round_trip_safe(payload):
        return  # The JSON model would alter this payload: never worth the risk.
    try:
        encoded = json.dumps(_encode(payload))
    except (TypeError, ValueError):
        return  # Something the JSON model cannot hold: compute it every time.
    _load()[str(plugin_dir)] = {"sig": signature, "json": encoded}
    _persist()
