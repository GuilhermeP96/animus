"""Delegated, workspace-bound read access for the Muse connector."""

from functools import lru_cache
from uuid import UUID

import httpx
import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from ..multitenant import (
    AUTH_ENTRA_OIDC, DEFAULT_INSTANCE_ID, DEFAULT_USER_ID, accessible_workspace_ids,
    bind_node, get_or_create_user, log_audit, user_for_node,
)
from .admin_auth import AdminSession, require_admin
from .admin_routes import templates
from .app import get_config, get_engine, get_instance_id
from .oidc import EntraOIDC, OIDCError, entra_subject
from .peer_keys import provisioned_peer_ids

router = APIRouter()


def _connector_settings(request: Request):
    config = get_config()
    if get_instance_id(request) != DEFAULT_INSTANCE_ID:
        raise HTTPException(status_code=404, detail="Connector unavailable")
    try:
        settings = (
            str(UUID(config.entra_tenant_id)), str(UUID(config.entra_client_id)),
            str(UUID(config.entra_connector_client_id)), str(UUID(config.entra_owner_object_id)),
        )
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=404, detail="Connector unavailable") from None
    if settings[1] == settings[2]:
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
            "SELECT workspace_id FROM connector_workspaces WHERE user_id = ? AND client_id = ?",
            (user_id, client_id),
        ).fetchone()
        rows = engine.conn.execute("SELECT id, name FROM workspaces ORDER BY name, id").fetchall()
    return {"workspaces": [dict(row) for row in rows if row["id"] in available],
            "selected_workspace_id": current[0] if current and current[0] in available else None}


class WorkspaceSelection(BaseModel):
    user_id: str = Field(default=DEFAULT_USER_ID, max_length=128)
    workspace_id: str | None = Field(default=None, max_length=128)


@router.put("/admin/api/connectors/workspaces")
async def select_workspace(request: Request, selection: WorkspaceSelection,
                           session: AdminSession = Depends(require_admin)):
    engine = _require_owner(request, session)
    _, _, client_id, _ = _connector_settings(request)
    user_id = selection.user_id
    workspace_id = selection.workspace_id
    with engine._lock, engine.conn:
        if workspace_id is None:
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
            if not active or workspace_id not in accessible_workspace_ids(
                engine.conn, user_id, DEFAULT_INSTANCE_ID,
            ):
                raise HTTPException(status_code=403, detail="This account cannot access that workspace")
            engine.conn.execute(
                "INSERT INTO connector_workspaces (user_id, client_id, workspace_id) VALUES (?, ?, ?)"
                " ON CONFLICT(user_id, client_id) DO UPDATE SET workspace_id = excluded.workspace_id",
                (user_id, client_id, workspace_id),
            )
            log_audit(engine.conn, session.user_id, "connector.workspace.select",
                      workspace_id=workspace_id, detail=user_id)
    return {"selected_workspace_id": workspace_id}


class ConnectorSearch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=512)
    limit: int = Field(default=10, ge=1, le=20)


def _search_for_subject(subject: str, client_id: str, data: ConnectorSearch):
    engine = get_engine()
    with engine._lock:
        user = _active_user(engine.conn, subject)
        if user:
            grant = engine.conn.execute(
                "SELECT workspace_id FROM connector_workspaces WHERE user_id = ? AND client_id = ?",
                (user[0], client_id),
            ).fetchone()
            if grant and grant[0] in accessible_workspace_ids(engine.conn, user[0], DEFAULT_INSTANCE_ID):
                matches = engine.search(data.query, allowed_workspace_ids=[grant[0]], limit=data.limit)
                return {"results": [{
                    "id": row["id"], "title": row["title"], "excerpt": row["content"][:2000],
                    "timestamp": row["timestamp"],
                } for row in matches]}
    raise HTTPException(status_code=403, detail="There is no accessible selected workspace")


@router.post("/api/connectors/search")
async def search_workspace(request: Request, data: ConnectorSearch, response: Response,
                           authorization: str = Header(default="")):
    tenant, audience, client_id, _ = _connector_settings(request)
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 16000:
        raise HTTPException(status_code=401, detail="An Entra access token is required",
                            headers={"WWW-Authenticate": "Bearer"})
    try:
        subject = await run_in_threadpool(
            _verifier(tenant, audience).validate_connector_token, token, client_id,
        )
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail="Entra ID is unavailable") from None
    except (OIDCError, jwt.PyJWTError, AttributeError, KeyError, TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid Entra connector token",
                            headers={"WWW-Authenticate": "Bearer"}) from None
    response.headers["Cache-Control"] = "private, no-store"
    return await run_in_threadpool(_search_for_subject, subject, client_id, data)
