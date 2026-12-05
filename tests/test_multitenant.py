"""Tests for multi-user / multi-instance support (0.10.0).

Isolation, links (share by reference), transfer, instance routing and
the #13 / #14 fixes.
"""

from __future__ import annotations

import json
import os

import pytest
from fastapi import HTTPException

from animus.collector.models import Memory, MemoryType
from animus.multitenant import (
    DEFAULT_AREA_ID, DEFAULT_INSTANCE_ID, DEFAULT_TENANT_ID,
    AccessScope, InvalidArea, accessible_workspace_ids, adopt_legacy_memories,
    add_member, bind_node, create_area, create_link, create_user,
    create_workspace, ensure_multitenant_schema, mirror_workspace_by_link,
    redeem_link, resolve_link, revoke_link, scope_for_node,
    transfer_workspace,
)
from animus.network.crypto import (
    derive_instance_peer_key, derive_user_peer_key,
)
from animus.server import app as _app_module  # noqa: F401 — init app before admin_routes (circular import)
from animus.server.admin_routes import _provisioned_peer_secret
from animus.server.instances import resolve_instance_id, valid_instance_id


def _mem(node: str, workspace: str, content: str, **kw) -> Memory:
    return Memory(
        type=MemoryType.COPILOT_CHAT,
        source_node=node,
        source_path=f"/test/{node}.json",
        workspace=workspace,
        title=f"note {content[:20]}",
        content=content,
        **kw,
    )


def _shared_area(conn, owner: str) -> str:
    return create_area(conn, kind="user_shared", owner_user_id=owner)


class TestSchema:
    def test_multitenant_tables_created(self, engine):
        tables = {t["name"] for t in engine.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for expected in ("tenants", "users", "instances", "areas",
                         "workspaces", "workspace_members", "workspace_links",
                         "group_mappings", "audit_log"):
            assert expected in tables

    def test_default_tenant_instance_area_seeded(self, engine):
        row = engine.conn.execute(
            "SELECT id FROM tenants WHERE id = ?", (DEFAULT_TENANT_ID,)).fetchone()
        assert row is not None
        row = engine.conn.execute(
            "SELECT id FROM instances WHERE id = ?", (DEFAULT_INSTANCE_ID,)).fetchone()
        assert row is not None
        row = engine.conn.execute(
            "SELECT id, kind FROM areas WHERE id = ?", (DEFAULT_AREA_ID,)).fetchone()
        assert row is not None and row[1] == "private"

    def test_memories_carry_scope_columns(self, engine, sample_memory):
        engine.index_memory(sample_memory, scope={
            "tenant_id": "default", "instance_id": "default",
            "area_id": "private-default", "workspace_id": "ws-1",
            "owner_user_id": "user-a",
        })
        row = engine.conn.execute(
            "SELECT tenant_id, instance_id, area_id, workspace_id, owner_user_id"
            " FROM memories WHERE id = ?", (sample_memory.id,)).fetchone()
        assert tuple(row) == ("default", "default", "private-default", "ws-1", "user-a")


class TestIsolation:
    def test_user_a_cannot_see_user_b_memories(self, engine):
        conn = engine.conn
        a = create_user(conn, external_id="ext-a", email="a@example.com")
        b = create_user(conn, external_id="ext-b", email="b@example.com")
        wa = create_workspace(conn, area_id=DEFAULT_AREA_ID, name="proj-a", owner_user_id=a)
        wb = create_workspace(conn, area_id=DEFAULT_AREA_ID, name="proj-b", owner_user_id=b)
        engine.index_memory(_mem("node-a", "proj-a", "secret alpha plan"),
                            scope={"workspace_id": wa, "owner_user_id": a})
        engine.index_memory(_mem("node-b", "proj-b", "secret beta plan"),
                            scope={"workspace_id": wb, "owner_user_id": b})

        allowed_a = accessible_workspace_ids(conn, a)
        assert allowed_a == [wa]
        results = engine.search("secret plan", allowed_workspace_ids=allowed_a)
        assert len(results) == 1
        assert results[0]["workspace_id"] == wa

        allowed_b = accessible_workspace_ids(conn, b)
        results = engine.search("secret plan", allowed_workspace_ids=allowed_b)
        assert len(results) == 1
        assert results[0]["workspace_id"] == wb

    def test_empty_scope_reads_nothing(self, engine, sample_memory):
        engine.index_memory(sample_memory)
        assert engine.search("Docker", allowed_workspace_ids=[]) == []
        assert engine.get_recent(allowed_workspace_ids=[]) == []

    def test_private_area_is_single_user(self, engine):
        conn = engine.conn
        a = create_user(conn, external_id="ext-a", email="a@example.com")
        b = create_user(conn, external_id="ext-b", email="b@example.com")
        wa = create_workspace(conn, area_id=DEFAULT_AREA_ID, name="only-a", owner_user_id=a)
        with pytest.raises(InvalidArea, match="private"):
            add_member(conn, workspace_id=wa, user_id=b, role="viewer")

    def test_shared_area_allows_many_users(self, engine):
        conn = engine.conn
        a = create_user(conn, external_id="ext-a", email="a@example.com")
        b = create_user(conn, external_id="ext-b", email="b@example.com")
        area = _shared_area(conn, a)
        ws = create_workspace(conn, area_id=area, name="team-ws", owner_user_id=a)
        add_member(conn, workspace_id=ws, user_id=b, role="viewer")
        assert set(accessible_workspace_ids(conn, b)) == {ws}


class TestLinks:
    def test_link_grants_and_revocation_cuts_access(self, engine):
        conn = engine.conn
        owner = create_user(conn, external_id="ext-a", email="a@example.com")
        guest = create_user(conn, external_id="ext-g", email="g@example.com")
        area = _shared_area(conn, owner)
        ws = create_workspace(conn, area_id=area, name="shared-ws",
                              owner_user_id=owner)
        engine.index_memory(_mem("node-a", "shared-ws", "linkable secret"),
                            scope={"workspace_id": ws, "owner_user_id": owner})
        assert accessible_workspace_ids(conn, guest) == []

        token, link_id = create_link(conn, workspace_id=ws, created_by=owner,
                                     role="viewer", max_uses=10)
        resolved = resolve_link(conn, token)
        assert resolved is not None and resolved["workspace_id"] == ws
        # Accepting the link gives the guest read access.
        redeemed = redeem_link(conn, token=token, user_id=guest)
        assert redeemed == ws
        assert ws in accessible_workspace_ids(conn, guest)
        results = engine.search("linkable", allowed_workspace_ids=[ws])
        assert len(results) == 1

        revoke_link(conn, link_id=link_id, actor_user_id=owner)
        assert resolve_link(conn, token) is None
        # Revocation cuts access immediately (link-granted membership removed).
        assert ws not in accessible_workspace_ids(conn, guest)
        assert engine.search(
            "linkable",
            allowed_workspace_ids=accessible_workspace_ids(conn, guest)) == []

    def test_transfer_and_mirror_do_not_duplicate_content(self, engine):
        conn = engine.conn
        owner = create_user(conn, external_id="ext-a", email="a@example.com")
        area = _shared_area(conn, owner)
        ws = create_workspace(conn, area_id=area, name="src", owner_user_id=owner)
        mem = _mem("node-a", "src", "unique content to mirror")
        engine.index_memory(mem, scope={"workspace_id": ws, "owner_user_id": owner})

        # Transfer moves the workspace (same id, no copy).
        target_area = _shared_area(conn, owner)
        transfer_workspace(conn, workspace_id=ws, new_area_id=target_area,
                           actor_user_id=owner)
        assert engine.conn.execute(
            "SELECT COUNT(*) FROM memories WHERE id = ?", (mem.id,)).fetchone()[0] == 1
        assert engine.conn.execute(
            "SELECT area_id FROM workspaces WHERE id = ?", (ws,)).fetchone()[0] == target_area

        mirror = mirror_workspace_by_link(
            conn, source_workspace_id=ws, area_id=target_area,
            name="src-mirror", owner_user_id=owner)
        # Mirror is a second workspace row referencing the same memories.
        assert mirror != ws
        rows = engine.conn.execute(
            "SELECT COUNT(*) FROM memories WHERE id = ?", (mem.id,)).fetchone()[0]
        assert rows == 1  # content stored once
        from animus.multitenant import resolve_reference
        assert resolve_reference(conn, mirror, mem.id) is not None


class TestInstances:
    def test_prefix_routing(self):
        instance_id, stripped = resolve_instance_id("/i/acme/api/search", {})
        assert instance_id == "acme" and stripped == "/api/search"
        instance_id, stripped = resolve_instance_id("/api/search", {})
        assert instance_id == "default" and stripped == "/api/search"
        instance_id, stripped = resolve_instance_id(
            "/api/search", {"x-animus-instance": "acme"})
        assert instance_id == "acme"

    def test_invalid_instance_ids_rejected(self):
        assert not valid_instance_id("../escape")
        assert not valid_instance_id("has space")
        assert valid_instance_id("acme-1")

    def test_per_instance_peer_keys_differ(self):
        k1 = derive_instance_peer_key("secret", "inst-a", "node-1")
        k2 = derive_instance_peer_key("secret", "inst-b", "node-1")
        assert k1 != k2
        u1 = derive_user_peer_key("secret", "inst-a", "user-a", "node-1")
        u2 = derive_user_peer_key("secret", "inst-a", "user-b", "node-1")
        assert u1 != u2

    def test_node_binding_scopes_access(self, engine):
        conn = engine.conn
        user = create_user(conn, external_id="ext-a", email="a@example.com")
        ws = create_workspace(conn, area_id=DEFAULT_AREA_ID, name="bound",
                              owner_user_id=user)
        bind_node(conn, instance_id=DEFAULT_INSTANCE_ID, node_id="node-9",
                  user_id=user)
        scope = scope_for_node(conn, "node-9")
        assert isinstance(scope, AccessScope)
        assert scope.user_id == user
        assert scope.allowed_workspace_ids == [ws]
        # An unbound node falls back to the default user (legacy behaviour).
        fallback = scope_for_node(conn, "unknown-node")
        assert fallback.user_id == "default-user"


class TestLegacyAdoption:
    def test_adopt_legacy_memories(self, engine, sample_memory):
        engine.index_memory(sample_memory)  # no scope -> workspace_id NULL
        adopted = adopt_legacy_memories(engine.conn)
        assert adopted == 1
        row = engine.conn.execute(
            "SELECT workspace_id, area_id FROM memories WHERE id = ?",
            (sample_memory.id,)).fetchone()
        assert row[0] and row[1] == DEFAULT_AREA_ID
        # Second call is a no-op.
        assert adopt_legacy_memories(engine.conn) == 0


class TestIssue13:
    @pytest.mark.skipif(os.name != "posix", reason="POSIX owner and mode are required by the Hub registry")
    def test_unknown_node_returns_409_with_provisioned_list(self, hub_config, tmp_path):
        hub_config.server_peer_keys_file = tmp_path / "registry.json"
        secret = "aB3dEf7hJk2mNp5Qr8sTv1wXy4zA6bC9dE0fG3hJk5mN8pQ2rS7tUv0wXyZ1aB4"
        registry = tmp_path / "registry.json"
        registry.write_text(json.dumps({
            "version": 1,
            "peers": {"node-1": {"enabled": True, "secret": secret}},
        }))
        registry.chmod(0o600)  # peer registry must be a private file
        with pytest.raises(HTTPException) as exc:
            _provisioned_peer_secret(hub_config, "no-such-node")
        assert exc.value.status_code == 409
        assert "Provisioned nodes: node-1" in exc.value.detail
