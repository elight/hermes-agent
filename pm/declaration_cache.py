"""Cross-process cache for plugin declarations, keyed by stat signatures.

PM recomputes the venv expected stamp on every currency probe, and every
managed worker spawn runs that probe in a fresh nested interpreter (measured
2026-12-05: 11.4 s, dominated by re-reading ~126 plugin declaration trees).
A declaration is a pure function of a few files' bytes, so it can be reused
across processes. Entries are validated against the stat identity (dev, ino,
size, mtime_ns, ctime_ns, plus a broken-symlink marker) of the four paths the
declaration read observes — ``plugin.yaml``, ``plugin.yml``, ``plugin.json``,
``pyproject.toml`` — and of the plugin directory itself.

That watch is total, not an over-watch gamble. ``_read_python_declaration``
opens exactly those paths (the portable branch validates the root
``plugin.json`` only), so no tree change that could alter a declaration can
miss its signature; a change to any other file leaves the declaration — and
a correct cache row for it — untouched. Whole-tree byte accuracy for build
members lives where it always lived: ``members_stamp`` re-reads every tree
byte on its own, independent of this cache. And ``_source_identity()``
namespaces every entry by the reading code's bytes, so if a future edit ever
makes the declaration read another file, every row here is invalidated before
it can serve stale.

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
# Every path the declaration read observes (see module docstring): the native
# manifest candidates, the portable manifest, and the pyproject. Presence,
# content, replacement and symlink breakage all move one of the stat fields.
DECLARATION_INPUT_NAMES = ("plugin.yaml", "plugin.yml", "plugin.json", "pyproject.toml")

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


def _entry_facts(digest, label: str, path: Path) -> bool:
    """Feed *digest* one observed state of *path*: content identity, broken-symlink
    marker, or absence — mirroring what the declaration read itself sees (it stats
    through symlinks and treats a missing file as absent). False on a doubt."""
    try:
        entry = os.stat(path)
    except FileNotFoundError:
        try:
            link = os.lstat(path)
        except FileNotFoundError:
            digest.update(f"{label}\0absent".encode())
            return True
        except OSError:
            return False
        digest.update(f"{label}\0broken\0{link.st_ino}\0{link.st_size}\0{link.st_mtime_ns}"
                      f"\0{link.st_ctime_ns}".encode())
        return True
    except OSError:
        return False
    digest.update(f"{label}\0{entry.st_dev}\0{entry.st_ino}\0{entry.st_size}\0{entry.st_mtime_ns}"
                  f"\0{entry.st_ctime_ns}".encode())
    return True


def _signature(plugin_dir: Path) -> str | None:
    """Stat identity of every path a declaration is computed from (module
    docstring), or None on any doubt: no cache row, compute fresh."""
    digest = hashlib.sha256()
    try:
        root = os.stat(plugin_dir)
    except OSError:
        return None  # missing or unreadable root: the read may still answer; never cache that
    digest.update(f"root\0{root.st_dev}\0{root.st_ino}".encode())
    for name in DECLARATION_INPUT_NAMES:
        if not _entry_facts(digest, name, plugin_dir / name):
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
        if (isinstance(document, dict) and document.get("version") == 2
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
    payload = json.dumps({"version": 2, "source": _source_identity(), "entries": entries})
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
