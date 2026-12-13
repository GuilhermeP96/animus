"""Curated workspace identity and filesystem evidence."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from pathlib import Path
from uuid import UUID, uuid4

from .collector.models import Memory

METADATA = Path(".animus") / "workspace.json"
_FILE_TYPES = {"workspace_memory", "prompt_file", "agent_file", "repo_note"}
_FINGERPRINT_IGNORED = {
    ".animus", ".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules",
}


def _identity(data: object) -> dict[str, str] | None:
    if not isinstance(data, dict):
        return None
    name = data.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 200:
        return None
    if any(ord(char) < 32 for char in name):
        return None
    try:
        uid = str(UUID(data.get("id", "")))
    except (ValueError, TypeError, AttributeError):
        return None
    return {"id": uid, "name": unicodedata.normalize("NFC", name.strip())}


def read_workspace(root: Path) -> dict[str, str] | None:
    marker = root / METADATA
    try:
        if marker.resolve() != marker or marker.stat().st_size > 4096:
            return None
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError):
        return None
    return _identity(data) if isinstance(data, dict) and data.get("schema") == 1 else None


def init_workspace(root: Path, name: str) -> dict[str, str]:
    """Register a real root without overwriting an existing identity."""
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Workspace root must be a directory")
    original = read_workspace(root)
    if original:
        if original["name"] != name.strip():
            raise ValueError("This root already has a different curated name")
        return original
    identity = _identity({"id": str(uuid4()), "name": name})
    if identity is None:
        raise ValueError("Invalid workspace name")
    path = root / METADATA
    if path.parent.resolve() != path.parent:
        raise ValueError("The .animus directory must be inside the workspace root")
    path.parent.mkdir(exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as file:
        json.dump({"schema": 1, **identity}, file, ensure_ascii=False, indent=2)
        file.write("\n")
    return identity


def alias_key(value: str) -> str:
    """Normalize syntactic aliases of a Windows drive root only."""
    value = unicodedata.normalize("NFC", value.strip())
    if (
        value and value[0].isascii() and value[0].isalpha()
        and value[1:] in {"", ":", "--", ":\\", ":/"}
    ):
        return value[0].lower() + ":"
    return value


def memory_identity(metadata: dict) -> dict[str, str] | None:
    return _identity(metadata.get("animus_workspace"))


def memory_directory(kind: str, metadata: dict, source_path: str) -> str | None:
    for key in ("workspace_root", "cwd"):
        value = metadata.get(key)
        if isinstance(value, str) and Path(value).is_absolute():
            return value
    if kind in _FILE_TYPES and Path(source_path).is_absolute():
        return str(Path(source_path).parent)
    return None


def _registered_root(value: str | None) -> tuple[Path, dict[str, str]] | None:
    if not value:
        return None
    try:
        directory = Path(value).resolve(strict=True)
        if directory.is_dir():
            for root in (directory, *directory.parents):
                if (root / METADATA).exists():
                    identity = read_workspace(root)
                    return (root, identity) if identity else None
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def identity_for_directory(value: str | None) -> dict[str, str] | None:
    registered = _registered_root(value)
    return registered[1] if registered else None


def curate_memory(memory: Memory, cache: dict) -> None:
    directory = memory_directory(memory.type.value, memory.metadata, memory.source_path)
    if directory not in cache:
        cache[directory] = identity_for_directory(directory)
    identity = cache[directory]
    if identity:
        memory.metadata.setdefault("workspace_alias", memory.workspace)
        memory.metadata["animus_workspace"] = identity
        memory.workspace = identity["name"]


def workspace_target(conn, area_id: str, user_id: str, memory: Memory) -> tuple[str, str]:
    """Resolve a curated identity or an explicitly approved source alias."""
    from .multitenant import AccessDenied, create_workspace, workspace_for_name

    identity = memory_identity(memory.metadata)
    alias = memory.metadata.get("workspace_alias") if identity else memory.workspace
    if not isinstance(alias, str) or len(alias) > 512:
        alias = memory.workspace[:512]
    key = alias_key(alias)
    node_id, source_type = memory.source_node, memory.type.value
    if not identity:
        rows = conn.execute(
            """SELECT DISTINCT w.id, w.name FROM workspace_aliases a
               JOIN workspaces w ON w.id = a.workspace_id
               WHERE w.area_id = ? AND a.node_id = ? AND a.source_type = ? AND a.alias_key = ?""",
            (area_id, node_id, source_type, key),
        ).fetchall()
        if len(rows) == 1 and conn.execute(
            """SELECT 1 FROM workspace_aliases WHERE workspace_id = ? AND node_id = ?
               AND source_type = ? AND alias_key = ? AND approved = 1""",
            (rows[0][0], node_id, source_type, key),
        ).fetchone():
            return rows[0][0], rows[0][1]
        if len(rows) > 1:
            raise AccessDenied("Workspace alias is ambiguous; curate the workspace root")
        return workspace_for_name(conn, area_id=area_id, name=memory.workspace,
                                  owner_user_id=user_id, commit=False), memory.workspace

    row = conn.execute(
        """SELECT w.id, w.name FROM workspace_identities i JOIN workspaces w ON w.id = i.workspace_id
           WHERE i.area_id = ? AND i.external_id = ? AND w.area_id = i.area_id""",
        (area_id, identity["id"]),
    ).fetchone()
    if row:
        workspace_id, name = row
    else:
        name = identity["name"]
        workspace_id = create_workspace(conn, area_id=area_id, name=name,
                                        owner_user_id=user_id, commit=False)
        conn.execute(
            "INSERT INTO workspace_identities (area_id, external_id, workspace_id) VALUES (?, ?, ?)",
            (area_id, identity["id"], workspace_id),
        )
    if key:
        conn.execute(
            """INSERT OR IGNORE INTO workspace_aliases
               (workspace_id, node_id, source_type, alias, alias_key) VALUES (?, ?, ?, ?, ?)""",
            (workspace_id, node_id, source_type, alias, key),
        )
    return workspace_id, name


def reconcile_local(conn, root: Path, node_id: str, *, apply: bool = False) -> dict:
    """Reclassify local rows only when their actual directory resolves to this marker."""
    root = root.resolve(strict=True)
    identity = read_workspace(root)
    if not identity:
        raise ValueError("Register the curated workspace root before reconciliation")
    evidence = fingerprint(root)
    cache = {}
    changes = []
    aliases = set()
    for memory_id, old_label, kind, raw, source_path in conn.execute(
        """SELECT id, workspace, type, metadata, source_path FROM memories
           WHERE source_node = ? AND workspace_id IS NULL AND json_valid(metadata)
           AND (json_type(metadata, '$.workspace_root') = 'text'
                OR json_type(metadata, '$.cwd') = 'text'
                OR type IN ('workspace_memory', 'prompt_file', 'agent_file', 'repo_note'))""",
        (node_id,),
    ):
        metadata = json.loads(raw)
        if not isinstance(metadata, dict):
            continue
        previous = memory_identity(metadata)
        if previous and previous != identity:
            continue
        directory = memory_directory(kind, metadata, source_path)
        if directory not in cache:
            cache[directory] = _registered_root(directory)
        if cache[directory] != (root, identity) or (previous and old_label == identity["name"]):
            continue
        metadata.setdefault("workspace_alias", old_label or "")
        metadata["animus_workspace"] = identity
        changes.append((identity["name"], json.dumps(metadata, ensure_ascii=False), memory_id))
        aliases.add(old_label or "")
    if apply:
        conn.executemany("UPDATE memories SET workspace = ?, metadata = ? WHERE id = ?", changes)
    return {"workspace": identity, "evidence": evidence, "matched": len(changes),
            "aliases": sorted(aliases), "applied": apply}


def fingerprint(root: Path) -> dict[str, str | int]:
    """Hash paths, file contents, and directories, excluding tool metadata and caches."""
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Workspace root must be a directory")
    digest = hashlib.sha256()
    files = 0
    byte_count = 0
    visited = 0
    pending = [root]
    while pending:
        directory = pending.pop()
        children = sorted(directory.iterdir(), key=lambda item: item.name)
        for path in children:
            if path.name in _FINGERPRINT_IGNORED:
                continue
            relative = path.relative_to(root).as_posix()
            visited += 1
            if visited > 20_000 or path.resolve() != path:
                raise ValueError("Workspace has too many entries or contains a linked path")
            if path.is_dir():
                pending.append(path)
                digest.update(json.dumps(["dir", relative]).encode("utf-8") + b"\n")
                continue
            if not path.is_file():
                raise ValueError("Workspace contains a non-regular file")
            before = path.stat()
            content = hashlib.sha256()
            with path.open("rb") as file:
                for chunk in iter(lambda: file.read(1024 * 1024), b""):
                    byte_count += len(chunk)
                    if byte_count > 512 * 1024 * 1024:
                        raise ValueError("Workspace exceeds the fingerprint size limit")
                    content.update(chunk)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError("A workspace file changed during fingerprinting")
            digest.update(json.dumps(["file", relative, content.hexdigest()]).encode("utf-8") + b"\n")
            files += 1
    if not files:
        raise ValueError("An empty directory is insufficient evidence")
    return {"sha256": digest.hexdigest(), "files": files}
