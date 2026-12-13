from datetime import datetime, timedelta, timezone
import io
import json
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import zipfile

import jwt
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from animus.collector.models import Memory, MemoryType
from animus.indexer.engine import IndexEngine
from animus.multitenant import (
    AREA_PRIVATE, DEFAULT_AREA_ID, DEFAULT_INSTANCE_ID, DEFAULT_USER_ID, AccessDenied,
    adopt_legacy_memories, bind_node, create_area, create_workspace, ensure_multitenant_schema,
    add_member, remove_member, scope_for_node,
)
from animus.network.sync import SyncProtocol
from animus.server.app import admin_router
from animus.server import admin_auth, admin_routes, connector_api, peer_enrollment
from animus.server import dot_mcp
from animus.server.oidc import EntraOIDC, entra_subject


@pytest.fixture
def provisioned_hub(monkeypatch, hub_config, engine, tmp_path):
    for name in ("Allowed", "Other"):
        engine.index_memory(Memory(
            type=MemoryType.USER_NOTE, source_node="enrolled-peer", workspace=name,
            content=f"needle in {name}",
        ))
    ensure_multitenant_schema(engine.conn)
    assert adopt_legacy_memories(engine.conn) == 2

    hub_config.entra_tenant_id = str(uuid4())
    hub_config.entra_client_id = str(uuid4())
    hub_config.entra_owner_object_id = str(uuid4())
    hub_config.entra_connector_client_id = str(uuid4())
    hub_config.entra_dot_client_id = str(uuid4())
    hub_config.entra_client_secret = str(uuid4())
    hub_config.entra_redirect_uri = "https://testserver/login/entra/callback"
    hub_config.server_peer_keys_file = tmp_path / "fixture-registry.json"
    monkeypatch.setattr(admin_routes, "provisioned_peer_ids", lambda path: ["enrolled-peer"])
    monkeypatch.setattr(admin_auth, "_ADMIN_SECRET_RAW", "local-fixture-session-secret")
    monkeypatch.setattr(admin_auth, "ADMIN_SECRET", str(uuid4()))
    for module in (admin_routes, connector_api, peer_enrollment):
        monkeypatch.setattr(module, "get_config", lambda: hub_config)
        monkeypatch.setattr(module, "get_engine", lambda: engine)

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk["kid"] = "fixture"
    monkeypatch.setattr(EntraOIDC, "_jwks", lambda self: {"keys": [jwk]})
    monkeypatch.setattr(EntraOIDC, "_discovery_doc", lambda self: {
        "authorization_endpoint": "https://login.microsoftonline.com/fixture/authorize",
    })
    monkeypatch.setattr(EntraOIDC, "exchange_code", lambda self, code, verifier: {"id_token": code})

    def mint(**claims):
        from time import time
        now = int(time())
        payload = {
            "oid": hub_config.entra_owner_object_id, "sub": "oidc-subject",
            "tid": hub_config.entra_tenant_id, "iat": now, "exp": now + 300,
            "aud": hub_config.entra_client_id,
            "iss": f"https://login.microsoftonline.com/{hub_config.entra_tenant_id}/v2.0",
            "preferred_username": "owner@example.test",
        }
        payload.update(claims)
        return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": "fixture"})

    app = FastAPI()
    app.include_router(admin_router)
    app.include_router(connector_api.router)
    app.include_router(dot_mcp.router)
    monkeypatch.setattr(dot_mcp, "get_config", lambda: hub_config)
    app.include_router(peer_enrollment.router)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        yield client, mint


def _login(client, mint, *, state_override=None, peer_code="", **claims):
    started = client.get("/login/entra", params={"peer_code": peer_code})
    assert started.status_code == 302
    params = parse_qs(urlsplit(started.headers["Location"]).query)
    claims.setdefault("nonce", params["nonce"][0])
    return client.get("/login/entra/callback", params={
        "code": mint(**claims), "state": state_override or params["state"][0],
    })


def test_owner_creates_and_downloads_for_a_new_peer(provisioned_hub, engine, monkeypatch, tmp_path):
    import hashlib

    client, mint = provisioned_hub
    path = "/admin/api/peers"
    origin = {"Origin": "https://testserver"}
    body = {"node_id": "new-peer"}
    monkeypatch.setattr(peer_enrollment, "reserved_peer_ids", lambda path: {"enrolled-peer", "disabled-peer"})
    monkeypatch.setattr(admin_routes, "peer_secret", lambda config, node_id: "")
    setup = "/admin/api/peers/setup.exe"
    executable = b"isolated test artifact"
    digest = hashlib.sha256(executable).hexdigest()
    (tmp_path / "AnimusPeerSetup.exe").write_bytes(executable)
    (tmp_path / "AnimusPeerSetup.sha256").write_text(digest, encoding="ascii")
    monkeypatch.setattr(admin_routes, "_WINDOWS_SETUP_DIR", tmp_path)

    assert client.post(path, json=body, headers=origin).status_code == 401
    assert client.get(setup).status_code == 401
    assert _login(client, mint).status_code == 302
    installer = client.get(setup)
    assert installer.status_code == 200
    assert installer.content == executable
    assert installer.headers["X-Animus-Package-SHA256"] == digest
    assert installer.headers["Cache-Control"] == "private, no-store"
    assert 'id="create-peer-form"' in client.get("/admin/peers").text
    assert client.post(path, json=body, headers={"Origin": "https://other.test"}).status_code == 403
    assert client.post(path, json={"node_id": "../invalid"}, headers=origin).status_code == 422
    assert client.post(path, json={"node_id": "disabled-peer"}, headers=origin).status_code == 409

    created = client.post(path, json=body, headers=origin)
    assert created.status_code == 201
    assert created.json() == body
    key = peer_enrollment.managed_peer_key(engine, body["node_id"])
    assert key
    assert client.post(path, json=body, headers=origin).status_code == 200
    assert peer_enrollment.managed_peer_key(engine, body["node_id"]) == key

    page = client.get("/admin/peers").text
    assert '<option value="new-peer">new-peer</option>' in page
    assert 'id="download-windows-script"' in page
    assert key not in page
    path = "/admin/api/peers/installer.zip"
    assert client.head(path, params=body).status_code == 204
    downloaded = client.get(path, params=body)
    assert downloaded.status_code == 200
    assert downloaded.headers["Cache-Control"] == "no-store"
    with zipfile.ZipFile(io.BytesIO(downloaded.content)) as kit:
        peer_env = kit.read("peer.env").decode("utf-8")
        assert body["node_id"] in peer_env and key in peer_env
        assert "install.ps1" in kit.namelist()
        assert kit.testzip() is None
        assert kit.read("AnimusPeerSetup.exe") == executable
        assert kit.getinfo("AnimusPeerSetup.exe").compress_type == zipfile.ZIP_STORED
        assert kit.read("AnimusPeerSetup.sha256").decode().strip() == digest
    revealed = client.post("/admin/api/peers/secret", params=body)
    assert revealed.json() == {"secret": key}
    assert revealed.headers["Cache-Control"] == "no-store"

    client.cookies.set(admin_auth.SESSION_COOKIE, admin_auth.create_session_token("legacy"))
    assert client.get(setup).status_code == 403
    assert client.post("/admin/api/peers", json={"node_id": "second-peer"}, headers=origin).status_code == 403
    assert client.get(path, params=body).status_code == 409
    monkeypatch.setattr(admin_routes, "peer_secret", lambda config, node_id: key if node_id == "enrolled-peer" else "")
    legacy = client.get(path, params={"node_id": "enrolled-peer"})
    assert legacy.status_code == 200
    with zipfile.ZipFile(io.BytesIO(legacy.content)) as kit:
        assert "AnimusPeerSetup.exe" not in kit.namelist()


def test_entra_owner_login_preserves_identity_and_enrolled_peers(provisioned_hub, hub_config, engine):
    client, mint = provisioned_hub
    assert _login(client, mint, state_override="wrong").status_code == 400
    assert _login(client, mint, nonce="wrong").status_code == 401
    assert _login(client, mint, oid=str(uuid4())).status_code == 403
    assert client.post("/admin/api/entra/users", json={"object_id": str(uuid4())}).status_code == 401
    assert _login(client, mint).status_code == 302
    assert _login(client, mint).status_code == 302
    subject = entra_subject(hub_config.entra_tenant_id, hub_config.entra_owner_object_id)
    assert engine.conn.execute("SELECT subject FROM users WHERE id = ?", (DEFAULT_USER_ID,)).fetchone()[0] == subject
    assert {row[0] for row in engine.conn.execute("SELECT owner_user_id FROM memories")} == {DEFAULT_USER_ID}
    assert len(scope_for_node(engine.conn, "enrolled-peer").allowed_workspace_ids) == 2
    with pytest.raises(AccessDenied, match="explicit user binding"):
        scope_for_node(engine.conn, "newly-provisioned-peer")
    added = client.post("/admin/api/entra/users", json={"object_id": str(uuid4())})
    assert added.status_code == 200 and added.json()["user_id"] != DEFAULT_USER_ID


def test_invited_entra_member_signs_in_and_can_only_approve_an_assigned_peer(
    provisioned_hub, engine, monkeypatch,
):
    client, mint = provisioned_hub
    assert _login(client, mint).status_code == 302
    member_oid = str(uuid4())
    user_id = client.post("/admin/api/entra/users", json={"object_id": member_oid}).json()["user_id"]
    area_id = create_area(engine.conn, owner_user_id=user_id, kind=AREA_PRIVATE)
    create_workspace(engine.conn, area_id=area_id, name="Member private workspace", owner_user_id=user_id)
    bind_node(engine.conn, instance_id=DEFAULT_INSTANCE_ID, node_id="member-peer", user_id=user_id)
    monkeypatch.setattr(peer_enrollment, "peer_secret_for_instance", lambda *_: "")

    assert _login(client, mint, oid=member_oid).headers["Location"] == "/account"
    page = client.get("/account")
    assert "Member private workspace" in page.text
    assert "Genetic Memory" not in page.text
    assert client.get("/admin").status_code == 401
    assert client.get("/admin/connectors").status_code == 401
    assert client.post("/admin/api/entra/users", json={"object_id": str(uuid4())}).status_code == 401

    for node_id, expected in (("member-peer", 303), ("enrolled-peer", 403), ("unassigned", 403)):
        enrollment = client.post("/api/peers/login/start", json={"node_id": node_id}).json()
        code = parse_qs(urlsplit(enrollment["verification_uri"]).query)["code"][0]
        approved = client.post("/admin/peers/authorize", data={"code": code},
                               headers={"Origin": "https://testserver"})
        assert approved.status_code == expected
        polled = client.post("/api/peers/login/poll", json={"poll_token": enrollment["poll_token"]})
        assert polled.status_code == (200 if expected == 303 else 202)
    assert scope_for_node(engine.conn, "member-peer").user_id == user_id

    with engine.conn:
        engine.conn.execute("UPDATE users SET disabled_at='revoked' WHERE id=?", (user_id,))
    assert client.get("/account").status_code == 403
    assert _login(client, mint, oid=member_oid).status_code == 403


def test_connector_requires_delegated_token_and_applies_selected_workspace(
    provisioned_hub, hub_config, engine,
):
    client, mint = provisioned_hub
    assert _login(client, mint).status_code == 302
    path = "/api/connectors/search"
    token = mint(azp=hub_config.entra_connector_client_id, ver="2.0", scp="Animus.Workspace.Read")
    headers = {"Authorization": f"Bearer {token}"}
    assert client.post(path, json={"query": "needle"}).status_code == 401
    id_headers = {"Authorization": f"Bearer {mint()}"}
    assert client.post(path, json={"query": "needle"}, headers=id_headers).status_code == 401
    other_app = mint(azp=str(uuid4()), ver="2.0", scp="Animus.Workspace.Read")
    assert client.post(path, json={"query": "needle"},
                       headers={"Authorization": f"Bearer {other_app}"}).status_code == 401
    assert client.post(path, json={"query": "needle"}, headers=headers).status_code == 403
    admin = "/admin/api/connectors/workspaces"
    items = {item["name"]: item["id"] for item in client.get(admin).json()["workspaces"]}
    assert client.put(admin, json={"workspace_id": items["Allowed"]}).status_code == 200
    found = client.post(path, json={"query": "needle"}, headers=headers)
    assert found.status_code == 200
    assert [entry["excerpt"] for entry in found.json()["results"]] == ["needle in Allowed"]
    assert client.post(path, json={"query": "needle", "workspace_id": items["Other"]},
                       headers=headers).status_code == 422
    assert client.put(admin, json={"workspace_id": items["Other"]}).status_code == 200
    found = client.post(path, json={"query": "needle"}, headers=headers)
    assert [entry["excerpt"] for entry in found.json()["results"]] == ["needle in Other"]
    selected = client.put(admin, json={"all_workspaces": True})
    assert selected.json() == {"selected_workspace_id": None, "all_workspaces": True}
    late = create_workspace(engine.conn, area_id=DEFAULT_AREA_ID, name="Later", owner_user_id=DEFAULT_USER_ID)
    engine.index_memory(
        Memory(type=MemoryType.USER_NOTE, source_node="enrolled-peer", content="needle in Later"),
        scope={"workspace_id": late, "owner_user_id": DEFAULT_USER_ID},
    )
    found = client.post(path, json={"query": "needle"}, headers=headers)
    assert {entry["excerpt"] for entry in found.json()["results"]} == {"needle in Allowed", "needle in Other"}
    remove_member(engine.conn, workspace_id=items["Other"], user_id=DEFAULT_USER_ID)
    found = client.post(path, json={"query": "needle"}, headers=headers)
    assert [entry["excerpt"] for entry in found.json()["results"]] == ["needle in Allowed"]
    assert client.put(admin, json={}).status_code == 200
    assert client.post(path, json={"query": "needle"}, headers=headers).status_code == 403


def test_connector_returns_matching_excerpt_and_contiguous_original_text(provisioned_hub, hub_config, engine):
    client, mint = provisioned_hub
    assert _login(client, mint).status_code == 302
    admin = "/admin/api/connectors/workspaces"
    workspaces = {row["name"]: row["id"] for row in client.get(admin).json()["workspaces"]}
    assert client.put(admin, json={"workspace_id": workspaces["Allowed"]}).status_code == 200
    doc = Memory(type=MemoryType.OBSIDIAN_NOTE, source_node="enrolled-peer",
                 workspace="Allowed", content="antes " * 500 + " sinalmatez " + " ação\n" * 2500)
    assert engine.index_memory(doc, synced=True, scope={
        "workspace_id": workspaces["Allowed"], "owner_user_id": DEFAULT_USER_ID,
    })
    token = mint(azp=hub_config.entra_connector_client_id, ver="2.0", scp="Animus.Workspace.Read")
    headers = {"Authorization": f"Bearer {token}"}
    found = client.post("/api/connectors/search", headers=headers, json={"query": "sinalmatez"})
    hit = found.json()["results"][0]
    assert hit["id"] == doc.id and hit["workspace"] == "Allowed" and hit["truncated"]
    assert "sinalmatez" in hit["excerpt"] and hit["content_length"] == len(doc.content)
    fetch = "/api/connectors/fetch"
    assert client.post(fetch, json={"id": doc.id}).status_code == 401
    assert client.get(fetch).status_code == 405
    first = client.post(fetch, headers=headers, json={"id": doc.id})
    assert first.headers["cache-control"] == "private, no-store"
    page = first.json()
    last = client.post(fetch, headers=headers, json={"id": doc.id, "offset": page["next_offset"]}).json()
    assert page["text"] + last["text"] == doc.content and last["next_offset"] is None
    assert client.put(admin, json={"workspace_id": workspaces["Other"]}).status_code == 200
    assert client.post(fetch, headers=headers, json={"id": doc.id}).status_code == 404


def test_admin_manages_each_connector_permission_by_email(
    provisioned_hub, hub_config, engine, monkeypatch,
):
    client, mint = provisioned_hub
    path = "/admin/api/connectors/permissions"
    assert client.get(path).status_code == 401
    assert _login(client, mint).status_code == 302
    view = client.get(path)
    assert view.headers["cache-control"] == "private, no-store"
    workspaces = {row["name"]: row["id"] for row in view.json()["workspaces"]}
    allowed, other = workspaces["Allowed"], workspaces["Other"]
    muse, dot = hub_config.entra_connector_client_id, hub_config.entra_dot_client_id
    assert {row["id"] for row in view.json()["connectors"]} == {muse, dot}
    assert 'id="permission-email" type="email"' in client.get("/admin/connectors").text

    legacy = "/admin/api/connectors/workspaces"
    assert client.put(legacy, json={"workspace_id": allowed}).status_code == 200
    grant = {"client_id": muse, "workspace_id": other, "email": "OWNER@example.test", "note": "Revisão"}
    assert client.post(path, json=grant, headers={"Origin": "https://other.test"}).status_code == 403
    assert client.post(path, json=grant).status_code == 200
    assert client.post(path, json={**grant, "client_id": dot}).status_code == 200
    assert client.post(path, json={**grant, "note": "Nota atualizada"}).status_code == 200
    all_workspaces = {**grant, "workspace_id": "all-current-workspaces", "note": ""}
    assert client.post(path, json=all_workspaces).status_code == 200

    def listed():
        return {(row["client_id"], row["workspace_id"]): row
                for row in client.get(path).json()["permissions"] if row["kind"] == "connector"}

    assert set(listed()) == {(muse, allowed), (muse, other), (dot, other)}
    assert listed()[muse, other]["active"]
    assert listed()[muse, other]["note"] == "Nota atualizada"
    revoke = {"client_id": muse, "workspace_id": other, "user_id": DEFAULT_USER_ID}
    assert client.request("DELETE", path, json=revoke).status_code == 200
    assert set(listed()) == {(muse, allowed), (dot, other)}
    token = mint(azp=muse, ver="2.0", scp="Animus.Workspace.Read")
    search = client.post("/api/connectors/search", json={"query": "needle"},
                         headers={"Authorization": f"Bearer {token}"})
    assert [row["workspace"] for row in search.json()["results"]] == ["Allowed"]

    oid = str(uuid4())
    registered = client.post("/admin/api/entra/users", json={"object_id": oid}).json()["user_id"]
    monkeypatch.setattr(EntraOIDC, "graph_users_by_email", lambda self, email: [
        {"id": oid, "mail": email, "accountEnabled": True},
    ])
    member_grant = {**grant, "email": "member@example.test"}
    assert client.post(path, json=member_grant).status_code == 403
    area = create_area(engine.conn, kind="user_shared", owner_user_id=DEFAULT_USER_ID)
    shared = create_workspace(engine.conn, area_id=area, name="Shared", owner_user_id=DEFAULT_USER_ID)
    add_member(engine.conn, workspace_id=shared, user_id=registered)
    assert client.post(path, json={**member_grant, "workspace_id": shared}).status_code == 200
    permission = listed()[muse, shared]
    assert permission["email"] == "member@example.test"
    assert permission["note"] == "Revisão"
    remove_member(engine.conn, workspace_id=shared, user_id=registered)
    assert not listed()[muse, shared]["active"]
    assert _login(client, mint, oid=oid, preferred_username="member@example.test").status_code == 302
    assert client.get(path).status_code == 401


def test_peer_permission_preserves_inheritance_and_blocks_read_and_write(
    provisioned_hub, engine,
):
    from animus.server.app import _ingest_peer_memories

    client, mint = provisioned_hub
    assert _login(client, mint).status_code == 302
    path = "/admin/api/connectors/permissions"
    view = client.get(path).json()
    workspaces = {row["name"]: row["id"] for row in view["workspaces"]}
    allowed, other = workspaces["Allowed"], workspaces["Other"]
    assert [item["id"] for item in view["peers"]] == ["enrolled-peer"]
    assert all(row["inherited"] for row in view["permissions"] if row["kind"] == "peer")
    bind_node(engine.conn, instance_id=DEFAULT_INSTANCE_ID, node_id="second-peer", user_id=DEFAULT_USER_ID)
    peer = {"kind": "peer", "client_id": "enrolled-peer", "workspace_id": allowed}
    assert client.request("DELETE", path, json={**peer, "user_id": DEFAULT_USER_ID}).status_code == 200
    listed = client.get(path).json()["permissions"]
    assert any(row["blocked"] and not row["active"] for row in listed if row["client_id"] == "enrolled-peer")
    scope = scope_for_node(engine.conn, "enrolled-peer")
    assert scope.allowed_workspace_ids == [other]
    assert set(scope_for_node(engine.conn, "second-peer").allowed_workspace_ids) == {allowed, other}
    note = Memory(type=MemoryType.USER_NOTE, source_node="enrolled-peer", workspace="Allowed", content="test")
    for target in (None, allowed):
        with pytest.raises(AccessDenied):
            _ingest_peer_memories(engine, scope, "enrolled-peer", [note], target)
    assert client.post(path, json={**peer, "email": "other@example.test"}).status_code == 403
    assert client.post(path, json={**peer, "workspace_id": other, "email": "owner@example.test",
                                  "note": "Existing note"}).status_code == 200
    all_peer = {**peer, "workspace_id": "all-current-workspaces", "email": "owner@example.test"}
    assert client.post(path, json=all_peer).status_code == 200
    assert set(scope_for_node(engine.conn, "enrolled-peer").allowed_workspace_ids) == {allowed, other}
    listed = [row for row in client.get(path).json()["permissions"] if row["client_id"] == "enrolled-peer"]
    assert {row["workspace_id"]: row["note"] for row in listed} == {allowed: "", other: "Existing note"}
    assert all(row["active"] for row in listed)

    oid = str(uuid4())
    member = client.post("/admin/api/entra/users", json={"object_id": oid}).json()["user_id"]
    with engine.conn:
        engine.conn.execute("UPDATE users SET email = ? WHERE id = ?", ("member@example.test", member))
    area = create_area(engine.conn, kind="user_shared", owner_user_id=DEFAULT_USER_ID)
    shared = create_workspace(engine.conn, area_id=area, name="Shared", owner_user_id=DEFAULT_USER_ID)
    add_member(engine.conn, workspace_id=shared, user_id=member)
    bind_node(engine.conn, instance_id=DEFAULT_INSTANCE_ID, node_id="member-peer", user_id=member)
    assert client.post(path, json={**all_peer, "client_id": "member-peer",
                                  "email": "member@example.test"}).status_code == 200
    member_rules = [row for row in client.get(path).json()["permissions"] if row["client_id"] == "member-peer"]
    assert [(row["workspace_id"], row["active"], row["inherited"]) for row in member_rules] == [
        (shared, True, False),
    ]


def test_workspace_page_reviews_observed_alias_but_refuses_cross_root_collision(provisioned_hub, engine):
    from animus.workspaces import workspace_target

    client, mint = provisioned_hub
    assert client.get("/admin/workspaces").status_code == 401
    assert _login(client, mint).status_code == 302
    memory = Memory(
        type=MemoryType.CLAUDE_CHAT, source_node="enrolled-peer", workspace="Curated",
        metadata={"workspace_alias": "X--", "animus_workspace": {"id": str(uuid4()), "name": "Curated"}},
    )
    with engine.conn:
        workspace_id, _ = workspace_target(engine.conn, DEFAULT_AREA_ID, DEFAULT_USER_ID, memory)
    page = client.get("/admin/workspaces")
    assert page.status_code == 200
    assert "X--" in page.text and "Confirmar alias" in page.text
    form = {"workspace_id": workspace_id, "node_id": "enrolled-peer", "source_type": "claude_chat",
            "alias": "X--", "approved": "1"}
    assert client.post("/admin/workspaces/aliases", data=form).status_code == 303
    assert "Desativar alias" in client.get("/admin/workspaces").text

    memory.metadata["animus_workspace"] = {"id": str(uuid4()), "name": "Separate"}
    memory.metadata["workspace_alias"] = "x:"
    with engine.conn:
        workspace_target(engine.conn, DEFAULT_AREA_ID, DEFAULT_USER_ID, memory)
    assert client.post("/admin/workspaces/aliases", data=form).status_code == 409


def test_dot_mcp_has_only_read_tools_and_requires_its_own_delegation(provisioned_hub, hub_config, engine):
    client, mint = provisioned_hub
    assert _login(client, mint).status_code == 302
    admin = "/admin/api/connectors/workspaces"
    allowed = next(i["id"] for i in client.get(admin).json()["workspaces"] if i["name"] == "Allowed")
    assert client.put(admin, json={"workspace_id": allowed}).status_code == 200
    cfg = client.get("/.well-known/oauth-protected-resource/mcp/dot").json()
    assert cfg["resource"] == "https://testserver/mcp/dot"
    assert cfg["scopes_supported"] == [f"api://{hub_config.entra_client_id}/Animus.Workspace.Read"]

    def rpc(method, params=None, headers=None):
        return client.post("/mcp/dot", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
        }).json()

    tools = rpc("tools/list")["result"]["tools"]
    assert {item["name"] for item in tools} == {"search", "fetch"}
    assert all(item["annotations"]["readOnlyHint"] for item in tools)
    args = {"name": "search", "arguments": {"query": "needle"}}
    assert "mcp/www_authenticate" in rpc("tools/call", args)["result"]["_meta"]
    muse = mint(azp=hub_config.entra_connector_client_id, ver="2.0", scp="Animus.Workspace.Read")
    wrong = rpc("tools/call", args, {"Authorization": f"Bearer {muse}"})["result"]
    assert "mcp/www_authenticate" in wrong["_meta"]
    dot = mint(azp=hub_config.entra_dot_client_id, ver="2.0", scp="Animus.Workspace.Read")
    headers = {"Authorization": f"Bearer {dot}"}
    assert rpc("tools/call", args, headers)["result"]["isError"]
    assert client.post("/api/connectors/search", headers=headers, json={"query": "needle"}).status_code == 401
    with engine.conn:
        engine.conn.execute(
            "INSERT INTO connector_workspaces (user_id,client_id,workspace_id) VALUES (?,?,?)",
            (DEFAULT_USER_ID, hub_config.entra_dot_client_id, allowed),
        )
    data = json.loads(rpc("tools/call", args, headers)["result"]["content"][0]["text"])
    assert [(row["workspace"], row["excerpt"]) for row in data["results"]] == [("Allowed", "needle in Allowed")]
    fetched = rpc("tools/call", {"name": "fetch", "arguments": {"id": data["results"][0]["id"]}}, headers)
    assert json.loads(fetched["result"]["content"][0]["text"])["text"] == "needle in Allowed"
    assert rpc("tools/call", {"name": "remember", "arguments": {}}, headers)["error"]["code"] == -32602


def test_connector_memory_sync_is_origin_scoped_and_reaches_updated_peers(
    provisioned_hub, hub_config, engine, tmp_path,
):
    client, mint = provisioned_hub
    assert _login(client, mint).status_code == 302
    admin = "/admin/api/connectors/workspaces"
    choices = {item["name"]: item["id"] for item in client.get(admin).json()["workspaces"]}
    workspace = choices["Allowed"]
    hub_config.connector_write_workspace_id = workspace
    assert client.put(admin, json={"workspace_id": workspace}).status_code == 200
    with engine.conn:
        engine.conn.execute(
            "INSERT INTO connector_workspaces (user_id,client_id,workspace_id) VALUES (?,?,?)",
            (DEFAULT_USER_ID, hub_config.entra_dot_client_id, workspace),
        )

    def bearer(app, scope):
        return {"Authorization": f"Bearer {mint(azp=app, ver='2.0', scp=scope)}"}

    muse_app = hub_config.entra_connector_client_id
    dot_app = hub_config.entra_dot_client_id
    read = "Animus.Workspace.Read"
    write = "Animus.Workspace.Write"
    muse = bearer(muse_app, f"{read} {write}")
    dot = bearer(dot_app, f"{read} {write}")
    sync = "/api/connectors/sync"
    note = {"external_id": "shared-key", "expected_revision": 0,
            "title": "Qualification", "text": "# Note\n\n**first**   \n"}
    assert client.post(sync, headers=bearer(muse_app, read), json=note).status_code == 401
    assert client.post(sync, headers=dot, json=note).status_code == 401
    assert client.post(sync, headers=muse, json={**note, "workspace_id": choices["Other"]}).status_code == 422
    created = client.post(sync, headers=muse, json=note)
    assert created.status_code == 200
    own = created.json()
    assert own["revision"] == 1
    assert client.post(sync, headers=muse, json=note).json() == own

    def project(peer):
        row = engine.conn.execute("SELECT * FROM memories WHERE id=?", (own["id"],)).fetchone()
        memories, skipped = SyncProtocol.memories_from_push({"memories": [dict(row)]})
        assert skipped == 0
        return peer.index_batch(memories, synced=True, from_hub=True), memories[0]

    peer = IndexEngine(tmp_path / "connector-peer.db")
    try:
        count, older = project(peer)
        assert count == 1
        edit = {**note, "expected_revision": 1, "text": "# Note\n\n**edited**   \n"}
        saved = client.post(sync, headers=muse, json=edit).json()
        assert saved == {**own, "revision": 2}
        assert project(peer)[0] == 1
        assert not peer.index_memory(older, synced=True, from_hub=True)
        assert tuple(peer.conn.execute(
            "SELECT content, sequence, synced FROM memories WHERE id=?", (own["id"],)
        ).fetchone()) == (edit["text"], 2, 1)
    finally:
        peer.close()
    assert client.post(sync, headers=muse, json=edit).json() == saved
    assert client.post(sync, headers=muse, json=note).status_code == 409
    fetched = client.post("/api/connectors/fetch", headers=muse, json={"id": own["id"]})
    assert fetched.json()["text"] == edit["text"]

    def dot_sync(headers, data):
        return client.post("/mcp/dot", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "sync_memory", "arguments": data},
        }).json()["result"]

    assert "mcp/www_authenticate" in dot_sync(bearer(dot_app, read), note)["_meta"]
    assert dot_sync(dot, edit)["isError"]
    separate = json.loads(dot_sync(dot, note)["content"][0]["text"])
    assert separate["id"] != own["id"]
    assert json.loads(dot_sync(dot, edit)["content"][0]["text"])["revision"] == 2
    assert engine.conn.execute(
        "SELECT count(*) FROM memories WHERE source_path=?", (note["external_id"],)
    ).fetchone()[0] == 2
    hub_config.connector_write_workspace_id = choices["Other"]
    assert client.post(sync, headers=muse, json=edit).status_code == 403
    hub_config.connector_write_workspace_id = workspace
    add_member(engine.conn, workspace_id=workspace, user_id=DEFAULT_USER_ID, role="viewer")
    assert client.post(sync, headers=muse, json=edit).status_code == 403


def test_entra_code_exchange_uses_certificate_assertion(tmp_path, monkeypatch):
    client_id = str(uuid4())
    tenant_id = str(uuid4())
    endpoint = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Animus fixture")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(private_key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now).not_valid_after(now + timedelta(days=1)).sign(private_key, hashes.SHA256()))
    certificate = tmp_path / "fixture.pem"
    certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key = tmp_path / "fixture.key"
    key.write_bytes(private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    oidc = EntraOIDC(tenant_id, client_id, redirect_uri="https://testserver/login/entra/callback",
                    certificate_file=certificate, private_key_file=key)
    monkeypatch.setattr(oidc, "_discovery_doc", lambda: {"token_endpoint": endpoint})
    httpx_client = httpx.Client

    def exchange(request):
        assert str(request.url) == endpoint
        payload = parse_qs(request.content.decode())
        assertion = payload["client_assertion"][0]
        assert "client_secret" not in payload
        assert payload["code_verifier"] == ["fixture-verifier"]
        assert payload["client_assertion_type"] == ["urn:ietf:params:oauth:client-assertion-type:jwt-bearer"]
        claims = jwt.decode(assertion, private_key.public_key(), "PS256", audience=endpoint, issuer=client_id)
        assert claims["sub"] == client_id
        assert claims["exp"] - claims["iat"] == 300
        assert "x5t#S256" in jwt.get_unverified_header(assertion)
        return httpx.Response(200, json={"id_token": "fixture"})

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: httpx_client(
        **kwargs, transport=httpx.MockTransport(exchange),
    ))
    assert oidc.exchange_code("fixture-code", "fixture-verifier")["id_token"] == "fixture"


def test_peer_enrollment_requires_datano_owner_and_uses_private_poll_token(
    provisioned_hub, engine, monkeypatch,
):
    client, mint = provisioned_hub
    monkeypatch.setattr(peer_enrollment, "peer_secret_for_instance", lambda *_: "")
    start = client.post("/api/peers/login/start", json={
        "node_id": "new-peer", "node_name": "Fixture desktop",
    })
    assert start.status_code == 200
    enrollment = start.json()
    code = parse_qs(urlsplit(enrollment["verification_uri"]).query)["code"][0]
    token = enrollment["poll_token"]
    assert token not in enrollment["verification_uri"]
    auth_path = "/admin/peers/authorize"
    poll_path = "/api/peers/login/poll"
    assert client.get(auth_path, params={"code": code}).headers["Location"] == f"/login/entra?peer_code={code}"
    assert client.post(auth_path, data={"code": code}).status_code == 403
    assert client.post(poll_path, json={"poll_token": token}).status_code == 202
    finished = _login(client, mint, peer_code=code)
    assert finished.headers["Location"] == f"{auth_path}?code={code}"
    page = client.get(auth_path, params={"code": code})
    assert "Fixture desktop" in page.text and token not in page.text
    assert client.post(auth_path, data={"code": code}, headers={"Origin": "https://other.test"}).status_code == 403
    assert client.post(auth_path, data={"code": code}, headers={"Origin": "https://testserver"}).status_code == 303
    received = client.post(poll_path, json={"poll_token": token})
    assert received.status_code == 200 and received.headers["Cache-Control"] == "no-store"
    key = received.json()["peer_key"]
    assert received.json()["node_id"] == "new-peer"
    assert peer_enrollment.managed_peer_key(engine, "new-peer") == key
    assert scope_for_node(engine.conn, "new-peer").user_id == DEFAULT_USER_ID
    assert client.delete("/admin/api/entra/peer-keys/new-peer").status_code == 200
    assert client.post(poll_path, json={"poll_token": token}).status_code == 404
    assert peer_enrollment.managed_peer_key(engine, "new-peer") == ""


def test_peer_login_cli_saves_new_credential_only_after_authenticated_sync(monkeypatch, tmp_path):
    import secrets
    import time
    import webbrowser

    from typer.testing import CliRunner

    from animus.cli import app as peer_cli
    from animus.config import AnimusConfig
    from animus.network.crypto import verify_auth_header

    cfg = AnimusConfig(data_dir=tmp_path, node_id="fixture-peer", node_role="peer")
    secret = secrets.token_urlsafe(48)
    opened = []
    saved = []
    monkeypatch.setattr(AnimusConfig, "load", lambda: cfg)
    monkeypatch.setattr(AnimusConfig, "save", lambda self: saved.append(self.hub_url))
    monkeypatch.setattr(webbrowser, "open", opened.append)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    httpx_client = httpx.Client

    def exchange(request):
        if request.url.path == "/api/peers/login/start":
            return httpx.Response(200, json={
                "verification_uri": "https://hub.test/admin/peers/authorize?code=fixture",
                "poll_token": "fixture-private-token", "expires_in": 600, "interval": 3,
            })
        if request.url.path == "/api/peers/login/poll":
            assert not saved
            return httpx.Response(200, json={"node_id": cfg.node_id, "peer_key": secret})
        assert request.url.path == "/api/sync/pull"
        assert not saved and verify_auth_header(secret, dict(request.headers), body=request.content)
        return httpx.Response(200, json={"count": 0})

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: httpx_client(
        transport=httpx.MockTransport(exchange), **kwargs,
    ))
    outcome = CliRunner().invoke(peer_cli, ["peer-login", "--hub", "https://hub.test"])
    assert outcome.exit_code == 0, outcome.output
    assert saved == ["https://hub.test"] and cfg.server_secret == secret
    assert len(opened) == 1 and "fixture-private-token" not in opened[0]
    assert secret not in outcome.output
