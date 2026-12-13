"""Delegated, workspace-bound access for personal connectors."""

import hashlib
import json
from datetime import datetime, timezone
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import jwt
from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from ..collector.models import CONNECTOR_SOURCE_PREFIX, Memory, MemoryType
from ..indexer.parser import extract_tags
from ..multitenant import (
    AREA_PRIVATE, AUTH_ENTRA_OIDC, DEFAULT_INSTANCE_ID, DEFAULT_USER_ID, ROLE_EDITOR,
    AccessDenied, accessible_workspace_ids, bind_node, get_or_create_user, log_audit,
    require_role, user_for_node,
)
from .admin_auth import AdminSession, require_admin
from .admin_routes import templates
from .app import _peers_with_status, get_config, get_engine, get_instance_id
from .oidc import EntraOIDC, OIDCError, entra_subject
from .peer_keys import provisioned_peer_ids

router = APIRouter()
READ_SCOPE = "Animus.Workspace.Read"
WRITE_SCOPE = "Animus.Workspace.Write"


def _connector_settings(request: Request, *, dot: bool = False):
    config = get_config()
    if get_instance_id(request) != DEFAULT_INSTANCE_ID:
        raise HTTPException(status_code=404, detail="Connector unavailable")
    try:
        settings = (
            str(UUID(config.entra_tenant_id)), str(UUID(config.entra_client_id)),
            str(UUID(config.entra_dot_client_id if dot else config.entra_connector_client_id)),
            str(UUID(config.entra_owner_object_id)),
        )
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=404, detail="Connector unavailable") from None
    if settings[1] == settings[2] or (dot and settings[2] == config.entra_connector_client_id.lower()):
        raise HTTPException(status_code=404, detail="Connector requires a separate OAuth client")
    return settings


@lru_cache(maxsize=4)
def _verifier(tenant_id: str, audience: str) -> EntraOIDC:
    return EntraOIDC(tenant_id, audience)


def _active_user(conn, subject: str):
    return conn.execute(
        "SELECT id FROM users WHERE auth_provider = ? AND subject = ? AND disabled_at IS NULL",
        (AUTH_ENTRA_OIDC, subject),
    ).fetchone()


def _require_owner(request: Request, session: AdminSession):
    config = get_config()
    try:
        subject = entra_subject(config.entra_tenant_id, config.entra_owner_object_id)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=404, detail="Entra owner unavailable") from None
    engine = get_engine()
    with engine._lock:
        active_owner = _active_user(engine.conn, subject)
    if (get_instance_id(request) != DEFAULT_INSTANCE_ID or session.user_id != DEFAULT_USER_ID
            or not active_owner or active_owner[0] != DEFAULT_USER_ID):
        raise HTTPException(status_code=403, detail="Sign in as the Entra Hub owner")
    return engine


@router.get("/admin/connectors", response_class=HTMLResponse)
async def connector_settings(request: Request, session: AdminSession = Depends(require_admin)):
    _require_owner(request, session)
    return templates.TemplateResponse(
        request, "connectors.html", {"session": session},
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/admin/workspaces", response_class=HTMLResponse)
async def workspace_settings(request: Request, session: AdminSession = Depends(require_admin)):
    engine = _require_owner(request, session)
    with engine._lock:
        conn = engine.conn
        allowed = set(accessible_workspace_ids(conn, session.user_id, DEFAULT_INSTANCE_ID))
        workspaces = [dict(row) for row in conn.execute(
            """SELECT w.id, w.name, i.external_id FROM workspaces w
               LEFT JOIN workspace_identities i ON i.workspace_id = w.id ORDER BY w.name, w.id"""
        ) if row["id"] in allowed]
        aliases = [dict(row) for row in conn.execute(
            """SELECT w.name, a.workspace_id, a.node_id, a.source_type, a.alias, a.approved
               FROM workspace_aliases a JOIN workspaces w ON w.id = a.workspace_id
               ORDER BY w.name, a.node_id, a.source_type, a.alias"""
        ) if row["workspace_id"] in allowed]
    return templates.TemplateResponse(
        request, "workspaces.html", {"session": session, "workspaces": workspaces, "aliases": aliases},
        headers={"Cache-Control": "private, no-store"},
    )


@router.post("/admin/workspaces/aliases")
async def review_workspace_alias(
    request: Request, workspace_id: str = Form(max_length=128), node_id: str = Form(max_length=128),
    source_type: str = Form(max_length=64), alias: str = Form(max_length=512),
    approved: bool = Form(), session: AdminSession = Depends(require_admin),
):
    engine = _require_owner(request, session)
    _verify_permission_origin(request)
    with engine._lock, engine.conn:
        conn = engine.conn
        conn.execute("BEGIN IMMEDIATE")
        if workspace_id not in accessible_workspace_ids(conn, session.user_id, DEFAULT_INSTANCE_ID):
            raise HTTPException(403, detail="Workspace indisponível.")
        key = workspace_id, node_id, source_type, alias
        observed = conn.execute(
            """SELECT a.alias_key, w.area_id FROM workspace_aliases a
               JOIN workspaces w ON w.id = a.workspace_id
               WHERE a.workspace_id = ? AND a.node_id = ? AND a.source_type = ? AND a.alias = ?""", key
        ).fetchone()
        if observed is None:
            raise HTTPException(404, detail="Alias ainda não observado para esta raiz.")
        if approved and conn.execute(
            """SELECT 1 FROM workspace_aliases a JOIN workspaces w ON w.id = a.workspace_id
               WHERE a.node_id = ? AND a.source_type = ? AND a.alias_key = ?
                 AND w.area_id = ? AND a.workspace_id != ? LIMIT 1""",
            (node_id, source_type, observed[0], observed[1], workspace_id),
        ).fetchone():
            raise HTTPException(409, detail="O mesmo alias foi observado em raízes diferentes.")
        conn.execute(
            """UPDATE workspace_aliases SET approved = ?
               WHERE workspace_id = ? AND node_id = ? AND source_type = ? AND alias = ?""",
            (int(approved), *key),
        )
        log_audit(conn, session.user_id, "workspace.alias.review", workspace_id=workspace_id,
                  detail=f"{node_id}: {source_type}: {int(approved)}")
    return RedirectResponse("/admin/workspaces", status_code=303)


class UserRegistration(BaseModel):
    object_id: UUID
    display_name: str = Field(default="", max_length=200)


class PeerBinding(BaseModel):
    node_id: str = Field(min_length=1, max_length=128)
    user_id: str = Field(default=DEFAULT_USER_ID, min_length=1, max_length=128)


@router.post("/admin/api/entra/users")
async def add_user(request: Request, data: UserRegistration,
                   session: AdminSession = Depends(require_admin)):
    engine = _require_owner(request, session)
    subject = entra_subject(get_config().entra_tenant_id, str(data.object_id))
    with engine._lock:
        user_id = get_or_create_user(
            engine.conn, auth_provider=AUTH_ENTRA_OIDC, subject=subject,
            display_name=data.display_name,
        )
    return {"user_id": user_id}


@router.post("/admin/api/entra/peers")
async def register_peer_binding(request: Request, data: PeerBinding,
                                session: AdminSession = Depends(require_admin)):
    engine = _require_owner(request, session)
    registry = get_config().server_peer_keys_file
    try:
        enabled = provisioned_peer_ids(registry) if registry else []
    except (OSError, ValueError, TypeError):
        raise HTTPException(status_code=503, detail="The peer registry is unavailable") from None
    if data.node_id not in enabled:
        raise HTTPException(status_code=404, detail="This peer is not provisioned")
    with engine._lock:
        user = engine.conn.execute(
            "SELECT 1 FROM users WHERE id = ? AND auth_provider = ? AND disabled_at IS NULL",
            (data.user_id, AUTH_ENTRA_OIDC),
        ).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="The Entra user is unavailable")
        current = user_for_node(engine.conn, instance_id=DEFAULT_INSTANCE_ID, node_id=data.node_id)
        if current and current != data.user_id:
            raise HTTPException(status_code=409, detail="This peer already belongs to another user")
        bind_node(engine.conn, instance_id=DEFAULT_INSTANCE_ID, node_id=data.node_id, user_id=data.user_id)
    return {"node_id": data.node_id, "user_id": data.user_id}


@router.get("/admin/api/connectors/workspaces")
async def selectable_workspaces(request: Request, user_id: str = DEFAULT_USER_ID,
                                session: AdminSession = Depends(require_admin)):
    engine = _require_owner(request, session)
    _, _, client_id, _ = _connector_settings(request)
    with engine._lock:
        available = set(accessible_workspace_ids(engine.conn, user_id, DEFAULT_INSTANCE_ID))
        current = engine.conn.execute(
            "SELECT workspace_id, workspace_ids FROM connector_workspaces WHERE user_id = ? AND client_id = ?",
            (user_id, client_id),
        ).fetchone()
        rows = engine.conn.execute("SELECT id, name FROM workspaces ORDER BY name, id").fetchall()
    return {"workspaces": [dict(row) for row in rows if row["id"] in available],
            "selected_workspace_id": current[0] if current and current[0] in available else None,
            "all_workspaces": bool(current and current[1] is not None)}


class WorkspaceSelection(BaseModel):
    user_id: str = Field(default=DEFAULT_USER_ID, max_length=128)
    workspace_id: str | None = Field(default=None, max_length=128)
    all_workspaces: bool = False


@router.put("/admin/api/connectors/workspaces")
async def select_workspace(request: Request, selection: WorkspaceSelection,
                           session: AdminSession = Depends(require_admin)):
    engine = _require_owner(request, session)
    _, _, client_id, _ = _connector_settings(request)
    user_id = selection.user_id
    workspace_id = selection.workspace_id
    if workspace_id is not None and selection.all_workspaces:
        raise HTTPException(status_code=422, detail="Choose one workspace or the current account scope")
    if selection.all_workspaces and user_id != session.user_id:
        raise HTTPException(status_code=403, detail="Only the signed-in owner can authorize their full scope")
    with engine._lock, engine.conn:
        if workspace_id is None and not selection.all_workspaces:
            engine.conn.execute(
                "DELETE FROM connector_workspaces WHERE user_id = ? AND client_id = ?",
                (user_id, client_id),
            )
            log_audit(engine.conn, session.user_id, "connector.workspace.revoke", detail=user_id)
        else:
            active = engine.conn.execute(
                "SELECT 1 FROM users WHERE id = ? AND disabled_at IS NULL AND auth_provider = ?",
                (user_id, AUTH_ENTRA_OIDC),
            ).fetchone()
            available = accessible_workspace_ids(engine.conn, user_id, DEFAULT_INSTANCE_ID)
            if not active or not available or (workspace_id is not None and workspace_id not in available):
                raise HTTPException(status_code=403, detail="This account cannot access that workspace")
            selected = json.dumps(available) if selection.all_workspaces else None
            _, notes = _read_permission(engine.conn, user_id, client_id)
            selected_ids = available if selection.all_workspaces else [workspace_id]
            selected_notes = {key: notes[key] for key in selected_ids if key in notes}
            engine.conn.execute(
                "INSERT INTO connector_workspaces (user_id, client_id, workspace_id, workspace_ids, workspace_notes)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id, client_id) DO UPDATE SET"
                " workspace_id = excluded.workspace_id, workspace_ids = excluded.workspace_ids,"
                " workspace_notes = excluded.workspace_notes",
                (user_id, client_id, workspace_id or "", selected, json.dumps(selected_notes)),
            )
            log_audit(engine.conn, session.user_id, "connector.workspace.select",
                      workspace_id=workspace_id or "",
                      detail=f"{user_id}: {len(available) if selection.all_workspaces else 1} workspaces")
    return {"selected_workspace_id": workspace_id, "all_workspaces": selection.all_workspaces}


def _configured_connectors(request: Request) -> dict[str, str]:
    configured = {}
    for label, dot in (("Muse", False), ("Dot", True)):
        try:
            client_id = _connector_settings(request, dot=dot)[2]
        except HTTPException:
            continue
        configured[client_id] = label
    return configured


def _selected_ids(workspace_id: str, workspace_ids: str | None) -> set[str]:
    return set(json.loads(workspace_ids)) if workspace_ids is not None else {workspace_id}


@router.get("/admin/api/connectors/permissions")
async def list_connector_permissions(request: Request, response: Response,
                                     session: AdminSession = Depends(require_admin)):
    engine = _require_owner(request, session)
    connectors = _configured_connectors(request)
    response.headers["Cache-Control"] = "private, no-store"
    with engine._lock:
        conn = engine.conn
        names = dict(conn.execute("SELECT id, name FROM workspaces ORDER BY name, id"))
        eligible = set(accessible_workspace_ids(conn, session.user_id, DEFAULT_INSTANCE_ID))
        rows = conn.execute(
            """SELECT g.user_id, g.client_id, g.workspace_id, g.workspace_ids, g.workspace_notes,
                      u.email, u.display_name, u.disabled_at, u.auth_provider
               FROM connector_workspaces g LEFT JOIN users u ON u.id = g.user_id
               ORDER BY u.email, g.client_id, g.user_id"""
        ).fetchall()
        access = {}
        permissions = []
        for row in rows:
            user_id, client_id, workspace_id, workspace_ids, notes, email, name, disabled, provider = row
            if user_id not in access:
                access[user_id] = set(accessible_workspace_ids(conn, user_id, DEFAULT_INSTANCE_ID))
            notes_by_workspace = json.loads(notes)
            for selected_id in sorted(_selected_ids(workspace_id, workspace_ids)):
                permissions.append({
                    "kind": "connector",
                    "user_id": user_id, "client_id": client_id, "workspace_id": selected_id,
                    "email": email or "", "name": name or "",
                    "connector": connectors.get(client_id, "Conector desativado"),
                    "workspace": names.get(selected_id, "Workspace indisponível"),
                    "note": notes_by_workspace.get(selected_id, ""),
                    "active": (client_id in connectors and disabled is None
                               and provider == AUTH_ENTRA_OIDC and selected_id in access[user_id]),
                })
        peers, peer_permissions = _peer_permissions(conn, names, access)
    return {
        "email": session.user,
        "connectors": [{"id": key, "name": name} for key, name in connectors.items()],
        "peers": peers,
        "workspaces": [{"id": key, "name": name} for key, name in names.items() if key in eligible],
        "permissions": permissions + peer_permissions,
    }


def _peer_permissions(conn, workspace_names: dict, access: dict) -> tuple[list, list]:
    labels = {item["node_id"]: item["display_name"] for item in _peers_with_status()}
    rules = {
        (node, user, workspace): (allowed, note)
        for node, user, workspace, allowed, note in conn.execute(
            """SELECT node_id, user_id, workspace_id, allowed, note
               FROM peer_workspace_permissions WHERE instance_id = ?""", (DEFAULT_INSTANCE_ID,)
        )
    }
    peers, permissions = [], []
    for node, user, email, name, disabled in conn.execute(
        """SELECT n.node_id, n.user_id, u.email, u.display_name, u.disabled_at
           FROM node_users n JOIN users u ON u.id = n.user_id
           WHERE n.instance_id = ? ORDER BY n.node_id""", (DEFAULT_INSTANCE_ID,)
    ):
        label = labels.get(node, node)
        if label != node:
            label = f"{label} · {node}"
        peers.append({"id": node, "name": label, "email": email or "", "active": disabled is None})
        if user not in access:
            access[user] = set(accessible_workspace_ids(conn, user, DEFAULT_INSTANCE_ID))
        for workspace in sorted(access[user], key=lambda key: (workspace_names.get(key, ""), key)):
            allowed, note = rules.get((node, user, workspace), (True, ""))
            permissions.append({
                "kind": "peer", "user_id": user, "client_id": node, "workspace_id": workspace,
                "email": email or "", "name": name or "", "connector": label,
                "workspace": workspace_names[workspace], "note": note,
                "active": bool(allowed) and disabled is None,
                "blocked": not allowed, "inherited": (node, user, workspace) not in rules,
            })
    return peers, permissions


class ConnectorPermissionTarget(BaseModel):
    kind: Literal["connector", "peer"] = "connector"
    client_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)


class ConnectorPermissionGrant(ConnectorPermissionTarget):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    email: str = Field(min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+$")
    note: str = Field(default="", max_length=500)


class ConnectorPermissionRevoke(ConnectorPermissionTarget):
    user_id: str = Field(min_length=1, max_length=128)


def _directory_subject(email: str) -> str:
    config = get_config()
    try:
        users = EntraOIDC.from_config(config).graph_users_by_email(email)
    except (httpx.HTTPError, jwt.PyJWTError, OIDCError, OSError, ValueError, KeyError, TypeError):
        raise HTTPException(503, detail="O diretório Datano não conseguiu confirmar este e-mail.") from None
    matches = [
        user for user in users if email in {
            str(user.get("mail") or "").casefold(),
            str(user.get("userPrincipalName") or "").casefold(),
        }
    ]
    if len(matches) != 1 or matches[0].get("accountEnabled") is not True:
        raise HTTPException(404, detail="O e-mail precisa identificar uma única conta ativa no tenant Datano.")
    try:
        return entra_subject(config.entra_tenant_id, matches[0]["id"])
    except (KeyError, ValueError, TypeError, AttributeError):
        raise HTTPException(503, detail="O Entra retornou uma identidade inválida.") from None


def _write_permission(conn, user_id: str, client_id: str, selected: set[str], notes: dict):
    if not selected:
        conn.execute(
            "DELETE FROM connector_workspaces WHERE user_id = ? AND client_id = ?",
            (user_id, client_id),
        )
        return
    workspace_id = next(iter(selected)) if len(selected) == 1 else ""
    workspace_ids = None if workspace_id else json.dumps(sorted(selected))
    conn.execute(
        """INSERT INTO connector_workspaces
           (user_id, client_id, workspace_id, workspace_ids, workspace_notes) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(user_id, client_id) DO UPDATE SET workspace_id = excluded.workspace_id,
           workspace_ids = excluded.workspace_ids, workspace_notes = excluded.workspace_notes""",
        (user_id, client_id, workspace_id, workspace_ids, json.dumps(notes)),
    )


def _read_permission(conn, user_id: str, client_id: str) -> tuple[set[str], dict]:
    row = conn.execute(
        """SELECT workspace_id, workspace_ids, workspace_notes FROM connector_workspaces
           WHERE user_id = ? AND client_id = ?""",
        (user_id, client_id),
    ).fetchone()
    return (_selected_ids(row[0], row[1]), json.loads(row[2])) if row else (set(), {})


def _verify_permission_origin(request: Request):
    origin = request.headers.get("origin")
    redirect = urlsplit(get_config().entra_redirect_uri)
    if origin is not None and origin != f"{redirect.scheme}://{redirect.netloc}":
        raise HTTPException(403, detail="Origem inválida para alterar permissões.")


def _set_peer_permission(conn, node_id, user_id, workspace_ids, allowed, note, *, keep_note=False):
    if user_for_node(conn, instance_id=DEFAULT_INSTANCE_ID, node_id=node_id) != user_id:
        raise HTTPException(403, detail="O peer precisa estar vinculado a esta conta.")
    conn.executemany(
        """INSERT INTO peer_workspace_permissions
           (instance_id, node_id, user_id, workspace_id, allowed, note) VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(instance_id, node_id, user_id, workspace_id)
           DO UPDATE SET allowed = excluded.allowed,
                         note = CASE WHEN ? THEN peer_workspace_permissions.note ELSE excluded.note END""",
        [(DEFAULT_INSTANCE_ID, node_id, user_id, workspace_id, int(allowed), note, keep_note)
         for workspace_id in workspace_ids],
    )


@router.post("/admin/api/connectors/permissions")
async def grant_connector_permission(request: Request, data: ConnectorPermissionGrant,
                                     session: AdminSession = Depends(require_admin)):
    engine = _require_owner(request, session)
    _verify_permission_origin(request)
    client_id = data.client_id
    if data.kind == "connector" and client_id not in _configured_connectors(request):
        raise HTTPException(404, detail="Este conector não está habilitado.")
    email = data.email.casefold()
    owner_email = email == session.user.casefold()
    subject = (None if owner_email or data.kind == "peer"
               else await run_in_threadpool(_directory_subject, email))
    workspace_id = data.workspace_id
    with engine._lock, engine.conn:
        conn = engine.conn
        conn.execute("BEGIN IMMEDIATE")
        if data.kind == "peer":
            user = conn.execute(
                """SELECT u.id FROM node_users n JOIN users u ON u.id = n.user_id
                   WHERE n.instance_id = ? AND n.node_id = ? AND u.disabled_at IS NULL
                   AND lower(u.email) = ?""",
                (DEFAULT_INSTANCE_ID, client_id, email),
            ).fetchone()
        else:
            user = (session.user_id,) if owner_email else _active_user(conn, subject)
        if not user:
            raise HTTPException(403, detail="A conta precisa ter acesso ao workspace no Animus.")
        user_id = user[0]
        available = set(accessible_workspace_ids(conn, user_id, DEFAULT_INSTANCE_ID))
        owner_available = set(accessible_workspace_ids(conn, session.user_id, DEFAULT_INSTANCE_ID))
        eligible = available & owner_available
        full_scope = workspace_id == "all-current-workspaces" and (owner_email or data.kind == "peer")
        requested = eligible if full_scope else {workspace_id}
        if not requested or not requested <= eligible:
            raise HTTPException(403, detail="A conta precisa ter acesso ao workspace no Animus.")
        if data.kind == "peer":
            _set_peer_permission(conn, client_id, user_id, requested, True, data.note,
                                 keep_note=full_scope and not data.note)
            log_audit(conn, session.user_id, "peer.workspace.allow", workspace_id=workspace_id,
                      detail=f"{user_id}: {client_id}")
            return {"saved": True}
        if not owner_email:
            conn.execute("UPDATE users SET email = ? WHERE id = ?", (email, user_id))
        selected, notes = _read_permission(conn, user_id, client_id)
        if full_scope and not data.note:
            for key in requested:
                notes.setdefault(key, "")
        else:
            notes.update(dict.fromkeys(requested, data.note))
        _write_permission(conn, user_id, client_id, selected | requested, notes)
        log_audit(conn, session.user_id, "connector.workspace.select", workspace_id=workspace_id,
                  detail=f"{user_id}: {client_id}")
    return {"saved": True}


@router.delete("/admin/api/connectors/permissions")
async def revoke_connector_permission(request: Request, data: ConnectorPermissionRevoke,
                                      session: AdminSession = Depends(require_admin)):
    engine = _require_owner(request, session)
    _verify_permission_origin(request)
    user_id, client_id, workspace_id = data.user_id, data.client_id, data.workspace_id
    with engine._lock, engine.conn:
        conn = engine.conn
        conn.execute("BEGIN IMMEDIATE")
        if data.kind == "peer":
            if workspace_id not in accessible_workspace_ids(conn, user_id, DEFAULT_INSTANCE_ID):
                raise HTTPException(404, detail="A conta do peer não tem acesso a este workspace.")
            _set_peer_permission(conn, client_id, user_id, {workspace_id}, False, "")
            log_audit(conn, session.user_id, "peer.workspace.revoke", workspace_id=workspace_id,
                      detail=f"{user_id}: {client_id}")
            return {"revoked": True}
        selected, notes = _read_permission(conn, user_id, client_id)
        if workspace_id not in selected:
            raise HTTPException(404, detail="Esta permissão já foi revogada.")
        selected.remove(workspace_id)
        notes.pop(workspace_id, None)
        _write_permission(conn, user_id, client_id, selected, notes)
        log_audit(conn, session.user_id, "connector.workspace.revoke", workspace_id=workspace_id,
                  detail=f"{user_id}: {client_id}")
    return {"revoked": True}


class ConnectorSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=10, ge=1, le=20)


class ConnectorFetch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=128)
    offset: int = Field(default=0, ge=0, le=2_147_483_647)


class ConnectorSync(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$",
                             description="Stable key assigned by this connector")
    expected_revision: int = Field(ge=0, le=2_147_483_647,
                                   description="Zero to create, current revision to edit")
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=12_000)


def _allowed_workspaces(conn, subject: str, client_id: str) -> list[str]:
    user = _active_user(conn, subject)
    if user:
        grant = conn.execute(
            "SELECT workspace_id, workspace_ids FROM connector_workspaces WHERE user_id = ? AND client_id = ?",
            (user[0], client_id),
        ).fetchone()
        if grant:
            selected = _selected_ids(grant[0], grant[1])
            available = set(accessible_workspace_ids(conn, user[0], DEFAULT_INSTANCE_ID))
            if allowed := sorted(selected & available):
                return allowed
    raise HTTPException(status_code=403, detail="There is no accessible selected workspace")


def _search_for_subject(subject: str, client_id: str, data: ConnectorSearch):
    engine = get_engine()
    with engine._lock:
        allowed = _allowed_workspaces(engine.conn, subject, client_id)
        rows = engine.search(
            data.query, allowed_workspace_ids=allowed, limit=data.limit, excerpts_only=True,
        )
    for row in rows:
        excerpt = (row["excerpt"] or "")[:2000]
        row["excerpt"] = excerpt
        row["truncated"] = len(excerpt) < row["content_length"] or excerpt.startswith(" … ")
    return {"results": rows}


_MEMORY_PAGE_SIZE = 12_000


def _fetch_for_subject(subject: str, client_id: str, data: ConnectorFetch):
    engine = get_engine()
    with engine._lock:
        allowed = _allowed_workspaces(engine.conn, subject, client_id)
        placeholders = ",".join("?" for _ in allowed)
        row = engine.conn.execute(
            f"""SELECT m.id,m.title,m.timestamp,w.name AS workspace,length(m.content) AS content_length,
                       substr(m.content, ?, ?) AS text
                FROM memories m JOIN workspaces w ON w.id=m.workspace_id
                WHERE m.id=? AND m.workspace_id IN ({placeholders})
                  AND coalesce(json_extract(m.metadata, '$.missing'), 0)=0""",
            (data.offset + 1, _MEMORY_PAGE_SIZE, data.id, *allowed),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    end = data.offset + _MEMORY_PAGE_SIZE
    return {**dict(row), "offset": data.offset,
            "next_offset": end if end < row["content_length"] else None}


def _sync_for_subject(subject: str, client_id: str, data: ConnectorSync):
    workspace_id = get_config().connector_write_workspace_id
    if not workspace_id:
        raise HTTPException(status_code=404, detail="Connector writes are unavailable")
    if not data.title.strip() or not data.text.strip() or "\x00" in data.title + data.text:
        raise HTTPException(status_code=422, detail="A title and valid memory text are required")
    try:
        data.title.encode("utf-8")
        data.text.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(status_code=422, detail="Invalid Unicode in memory") from None

    engine = get_engine()
    conn = engine.conn
    with engine._lock, conn:
        conn.execute("BEGIN IMMEDIATE")
        if workspace_id not in _allowed_workspaces(conn, subject, client_id):
            raise HTTPException(status_code=403, detail="Connector cannot write in the selected workspace")
        user_id = _active_user(conn, subject)[0]
        try:
            require_role(conn, workspace_id, user_id, ROLE_EDITOR)
        except AccessDenied:
            raise HTTPException(status_code=403, detail="Workspace editor access is required") from None
        workspace = conn.execute(
            """SELECT w.name, a.id, a.tenant_id FROM workspaces w JOIN areas a ON a.id=w.area_id
               WHERE w.id=? AND a.instance_id=? AND a.kind=? AND w.owner_user_id=?""",
            (workspace_id, DEFAULT_INSTANCE_ID, AREA_PRIVATE, user_id),
        ).fetchone()
        if workspace is None:
            raise HTTPException(status_code=403, detail="An owned private workspace is required")

        source = CONNECTOR_SOURCE_PREFIX + client_id
        identity = json.dumps([source, user_id, workspace_id, data.external_id])
        memory_id = hashlib.sha256(identity.encode()).hexdigest()[:32]
        prior = conn.execute(
            """SELECT source_node, owner_user_id, workspace_id, source_path, type,
                      sequence, title, content FROM memories WHERE id=?""", (memory_id,),
        ).fetchone()
        if prior and tuple(prior)[:5] != (
            source, user_id, workspace_id, data.external_id, MemoryType.USER_NOTE.value,
        ):
            raise HTTPException(status_code=409, detail="Memory identifier conflict")

        revision = prior["sequence"] if prior else 0
        if prior and prior["title"] == data.title and prior["content"] == data.text:
            return {"id": memory_id, "revision": revision, "workspace": workspace["name"]}
        if revision != data.expected_revision or revision >= 2_147_483_647:
            raise HTTPException(status_code=409, detail={"message": "Revision conflict", "revision": revision})

        revision += 1
        stamp = datetime.now(timezone.utc)
        memory = Memory(id=memory_id, type=MemoryType.USER_NOTE, source_node=source,
                        source_path=data.external_id, workspace=workspace["name"],
                        timestamp=stamp, title=data.title, content=data.text, sequence=revision)
        tags = json.dumps(sorted(extract_tags(memory)))
        if prior:
            conn.execute(
                "UPDATE memories SET timestamp=?, title=?, content=?, tags=?, sequence=? WHERE id=?",
                (stamp.isoformat(), data.title, data.text, tags, revision, memory_id),
            )
        else:
            conn.execute(
                """INSERT INTO memories (id, type, source_node, source_path, workspace, timestamp,
                   title, content, tags, sequence, synced, tenant_id, instance_id, area_id,
                   workspace_id, owner_user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)""",
                (memory_id, memory.type.value, source, data.external_id, workspace["name"],
                 stamp.isoformat(), data.title, data.text, tags, revision, workspace["tenant_id"],
                 DEFAULT_INSTANCE_ID, workspace["id"], workspace_id, user_id),
            )
        log_audit(conn, user_id, "connector.memory.sync", workspace_id, workspace["id"],
                  json.dumps({"id": memory_id, "client_id": client_id, "revision": revision}))
        engine._stats_generation += 1
    return {"id": memory_id, "revision": revision, "workspace": workspace["name"]}


async def _authorize_connector(request: Request, authorization: str, *, dot: bool = False,
                               scope: str = READ_SCOPE):
    tenant, audience, client_id, _ = _connector_settings(request, dot=dot)
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 16000:
        raise HTTPException(status_code=401, detail="An Entra access token is required",
                            headers={"WWW-Authenticate": "Bearer"})
    try:
        subject = await run_in_threadpool(
            _verifier(tenant, audience).validate_connector_token, token, client_id, scope,
        )
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail="Entra ID is unavailable") from None
    except (OIDCError, jwt.PyJWTError, AttributeError, KeyError, TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid Entra connector token",
                            headers={"WWW-Authenticate": "Bearer"}) from None
    return subject, client_id


@router.post("/api/connectors/search")
async def search_workspace(request: Request, data: ConnectorSearch, response: Response,
                           authorization: str = Header(default="")):
    subject, client_id = await _authorize_connector(request, authorization)
    response.headers["Cache-Control"] = "private, no-store"
    return await run_in_threadpool(_search_for_subject, subject, client_id, data)


@router.post("/api/connectors/fetch")
async def fetch_memory(request: Request, data: ConnectorFetch, response: Response,
                       authorization: str = Header(default="")):
    subject, client_id = await _authorize_connector(request, authorization)
    response.headers["Cache-Control"] = "private, no-store"
    return await run_in_threadpool(_fetch_for_subject, subject, client_id, data)


@router.post("/api/connectors/sync")
async def sync_connector_memory(request: Request, data: ConnectorSync, response: Response,
                                authorization: str = Header(default="")):
    auth = await _authorize_connector(request, authorization, scope=WRITE_SCOPE)
    response.headers["Cache-Control"] = "private, no-store"
    return await run_in_threadpool(_sync_for_subject, *auth, data)
