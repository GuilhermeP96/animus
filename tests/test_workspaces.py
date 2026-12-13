from pathlib import Path
from shutil import copytree

import pytest

from animus.collector.models import Memory, MemoryType
from animus.multitenant import (
    DEFAULT_AREA_ID,
    DEFAULT_USER_ID,
    AccessDenied,
    ensure_multitenant_schema,
)
from animus.workspaces import (
    alias_key,
    fingerprint,
    init_workspace,
    reconcile_local,
    workspace_target,
)


def _memory(alias, directory, kind=MemoryType.CLAUDE_CHAT):
    return Memory(type=kind, source_node="test-node", workspace=alias, content=f"test {alias}",
                  metadata={"cwd": str(directory)})


def test_curated_root_groups_tool_aliases_and_keeps_similar_projects_separate(engine, tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    identity = init_workspace(first, "Curado")
    assert init_workspace(first, "Curado") == identity
    other = init_workspace(second, "Curado")
    assert identity["id"] != other["id"]
    with pytest.raises(ValueError):
        init_workspace(first, "Outro nome")
    memories = [_memory("X:", first), _memory("x--", first, MemoryType.CODEX_CHAT), _memory("X", second)]
    engine.index_batch(memories)
    assert [row.workspace for row in memories] == ["Curado", "Curado", "Curado"]
    ensure_multitenant_schema(engine.conn)

    def destination(memory):
        return workspace_target(engine.conn, DEFAULT_AREA_ID, DEFAULT_USER_ID, memory)[0]

    original, same, different = map(destination, memories)
    assert original == same and original != different
    assert {alias_key(value) for value in ("x:", "x--", "X", "X:", "X--", "X:\\")} == {"x:"}
    assert alias_key("Projeto-X") != alias_key("projeto-x")

    engine.conn.execute("UPDATE workspace_aliases SET approved = 1 WHERE workspace_id = ?", (original,))
    with pytest.raises(AccessDenied):
        destination(_memory("x--", Path("unavailable")))
    assert destination(_memory("X:", Path("unavailable"), MemoryType.CODEX_CHAT)) == original
    assert destination(_memory("X:", Path("unavailable"), MemoryType.COPILOT_CHAT)) not in {original, different}


def test_retroactive_reconciliation_uses_real_root_and_preserves_ids(engine, tmp_path):
    root = tmp_path / "verified"
    root.mkdir()
    (root / "README.md").write_text("hello", encoding="utf-8")
    same_files = tmp_path / "similar"
    copytree(root, same_files)
    assert fingerprint(root) == fingerprint(same_files)
    alias_a, alias_b = _memory("X:", root), _memory("x--", root)
    unrelated = _memory("X", same_files)
    no_provenance = _memory("X--", Path("missing"))
    engine.index_batch([alias_a, alias_b, unrelated, no_provenance])
    identity = init_workspace(root, "Curado")
    with engine.conn:
        dry = reconcile_local(engine.conn, root, "test-node")
        assert dry["matched"] == 2 and not dry["applied"]
        assert reconcile_local(engine.conn, root, "test-node", apply=True)["matched"] == 2
    saved = dict(engine.conn.execute("SELECT id,workspace FROM memories"))
    assert saved == {alias_a.id: "Curado", alias_b.id: "Curado",
                     unrelated.id: "X", no_provenance.id: "X--"}
    assert reconcile_local(engine.conn, root, "test-node")["matched"] == 0
    assert reconcile_local(engine.conn, root, "other-node")["matched"] == 0
    assert fingerprint(root) == fingerprint(same_files)
    (same_files / "README.md").write_text("changed", encoding="utf-8")
    assert fingerprint(root) != fingerprint(same_files)
    assert identity == init_workspace(root, "Curado")
