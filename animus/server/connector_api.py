"""Delegated, workspace-bound access for personal connectors."""

import hashlib
import json
from datetime import datetime, timezone
from functools import lru_cache
from uuid import UUID

import httpx
import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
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
from .app import get_config, get_engine, get_instance_id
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
            engine.conn.execute(
                "INSERT INTO connector_workspaces (user_id, client_id, workspace_id, workspace_ids)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(user_id, client_id) DO UPDATE SET"
                " workspace_id = excluded.workspace_id, workspace_ids = excluded.workspace_ids",
                (user_id, client_id, workspace_id or "", selected),
            )
            log_audit(engine.conn, session.user_id, "connector.workspace.select",
                      workspace_id=workspace_id or "",
                      detail=f"{user_id}: {len(available) if selection.all_workspaces else 1} workspaces")
    return {"selected_workspace_id": workspace_id, "all_workspaces": selection.all_workspaces}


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
            selected = {grant[0]} if grant[1] is None else set(json.loads(grant[1]))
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
