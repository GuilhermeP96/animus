"""Admin panel routes — The Animus Interface."""

from __future__ import annotations

from starlette.concurrency import run_in_threadpool
from .peer_keys import peer_secret, provisioned_peer_ids
from ..indexer.engine import StatsUnavailable
from ..multitenant import DEFAULT_USER_ID

import hmac
import json
import logging
import re
import secrets
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import jwt

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from .turnstile import TurnstileError, public_config, verify_turnstile

from .admin_auth import (
    AdminSession,
    clear_session_cookie,
    create_session_token,
    get_current_session,
    require_admin,
    set_session_cookie,
    validate_credentials,
)
from .oidc import EntraOIDC, OIDCError, entra_subject, pkce_pair
from .app import (
    get_config, get_engine, _connected_peers, _peer_is_online,
    _peers_with_status,
)

logger = logging.getLogger("animus.admin")

# ── Templates ──
_template_dir = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(_template_dir))

# ── Router ──
router = APIRouter()


# ── Login ──

class LoginForm(BaseModel):
    username: str
    password: str


@router.get("/login", response_class=HTMLResponse, name="admin_login")
async def login_page(request: Request):
    session = get_current_session(request)
    if session:
        return RedirectResponse(url="/admin" if session.is_admin else "/account", status_code=302)
    return templates.TemplateResponse(request, "login.html", {
        "error": None, "turnstile": public_config(), "entra_enabled": _entra_available(request),
    })


@router.get('/login-security.js', include_in_schema=False)
async def login_security_script():
    return Response(content=(_template_dir.parent/'static/login-security.js').read_text(),
                    media_type='application/javascript', headers={'Cache-Control':'no-store'})

@router.post('/login', response_class=HTMLResponse)
async def login_submit(request: Request):
    size=request.headers.get('content-length', '0')
    if not size.isdecimal() or int(size) > 16384:
        raise HTTPException(status_code=413, detail='Formulário muito grande.')
    form = await request.form(max_files=0, max_fields=8)
    username, password = form.get('username', ''), form.get('password', '')
    status, error = 401, 'Acesso negado — credenciais inválidas'
    try:
        await verify_turnstile(form.get('cf-turnstile-response'))
        if not isinstance(username,str) or not isinstance(password,str) or len(username)>128 or len(password)>1024:
            raise TurnstileError()
        if validate_credentials(username, password):
            token = create_session_token(username)
            response = JSONResponse({'redirect':'/admin'}) if 'application/json' in request.headers.get('accept','') else RedirectResponse(url='/admin', status_code=302)
            set_session_cookie(response, token)
            return response
    except TurnstileError as denied:
        status, error = denied.status, str(denied)
    if 'application/json' in request.headers.get('accept',''):
        return JSONResponse({'error':error}, status_code=status)
    return templates.TemplateResponse(request, "login.html", {
        "error": error, "turnstile": public_config(), "entra_enabled": _entra_available(request),
    }, status_code=status)


@router.get("/logout")
async def logout(request: Request):
    response = RedirectResponse(url="/login", status_code=302)
    clear_session_cookie(response)
    return response


# ── Entra ID (OIDC) login ──────────────────────────────────────────

_ENTRA_TRANSACTION = "__Host-animus-entra"


def _entra_available(request: Request) -> bool:
    from . import admin_auth

    if getattr(request.state, "instance_id", "default") != "default":
        return False
    try:
        config = get_config()
        entra_subject(config.entra_tenant_id, config.entra_owner_object_id)
        UUID(config.entra_client_id)
        redirect = urlsplit(config.entra_redirect_uri)
    except (AssertionError, ValueError):
        return False
    return bool(
        admin_auth._ADMIN_SECRET_RAW and config.server_peer_keys_file
        and (config.entra_client_secret or (
            config.entra_client_certificate_file and config.entra_client_private_key_file
        ))
        and redirect.scheme == "https" and redirect.hostname and not redirect.username
        and redirect.path == "/login/entra/callback" and not redirect.query and not redirect.fragment
    )


@router.get("/login/entra", name="admin_login_entra")
async def login_entra(request: Request, peer_code: str = ""):
    """Begin single-tenant authorization for a registered Hub account."""
    if not _entra_available(request):
        raise HTTPException(status_code=404, detail="Entra ID login is not configured")
    if peer_code and not re.fullmatch(r"[a-f0-9]{32}", peer_code):
        raise HTTPException(status_code=400, detail="Invalid peer authorization code")
    client = EntraOIDC.from_config(get_config())
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    try:
        url = await run_in_threadpool(
            client.authorization_url, state, challenge, nonce=nonce,
        )
    except (httpx.HTTPError, ValueError, KeyError):
        raise HTTPException(status_code=503, detail="Entra ID is unavailable") from None
    response = RedirectResponse(url=url, status_code=302, headers={"Cache-Control": "no-store"})
    response.set_cookie(_ENTRA_TRANSACTION, f"{state}.{nonce}.{verifier}.{peer_code}",
                        httponly=True, secure=True, samesite="lax", max_age=600, path="/")
    return response


@router.get("/login/entra/callback", name="admin_login_entra_callback")
async def login_entra_callback(request: Request, code: str = "",
                               state: str = ""):
    """Accept only the configured owner and enabled Entra members."""
    from ..multitenant import AUTH_ENTRA_OIDC, AccessDenied, claim_legacy_owner

    if not _entra_available(request):
        raise HTTPException(status_code=404, detail="Entra ID login is not configured")
    config = get_config()
    transaction = request.cookies.get(_ENTRA_TRANSACTION, "").split(".")
    if (not code or not state.isascii() or len(transaction) not in {3, 4}
            or not hmac.compare_digest(transaction[0], state)):
        raise HTTPException(status_code=400, detail="Invalid Entra sign-in state")
    _, nonce, verifier, *continuation = transaction
    client = EntraOIDC.from_config(config)
    try:
        tokens = await run_in_threadpool(client.exchange_code, code, verifier)
        claims = await run_in_threadpool(client.validate_id_token, tokens["id_token"])
        if not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(claims["nonce"], nonce):
            raise OIDCError("Invalid Entra sign-in nonce")
        subject = entra_subject(claims["tid"], claims["oid"])
    except (httpx.HTTPError, jwt.PyJWTError, OIDCError, OSError, TypeError, ValueError, KeyError):
        raise HTTPException(status_code=401, detail="Entra ID sign-in could not be verified") from None

    is_owner = subject == entra_subject(config.entra_tenant_id, config.entra_owner_object_id)
    email = str(claims.get("preferred_username") or claims.get("email") or "")[:254]
    engine = get_engine()
    try:
        node_ids = tuple(provisioned_peer_ids(config.server_peer_keys_file)) if is_owner else ()
        with engine._lock:
            if is_owner:
                user_id = claim_legacy_owner(
                    engine.conn, subject=subject, email=email, legacy_node_ids=node_ids,
                    display_name=str(claims.get("name") or "")[:200],
                )
            else:
                user = engine.conn.execute(
                    "SELECT id FROM users WHERE auth_provider=? AND subject=? AND disabled_at IS NULL",
                    (AUTH_ENTRA_OIDC, subject),
                ).fetchone()
                if user is None:
                    raise HTTPException(status_code=403, detail="This Entra account has no Hub access")
                user_id = user[0]
    except AccessDenied:
        raise HTTPException(status_code=409, detail="The legacy owner is already assigned") from None
    except (OSError, ValueError, TypeError):
        raise HTTPException(status_code=503, detail="The peer registry is unavailable") from None
    token = create_session_token(email or user_id, user_id=user_id, is_admin=is_owner)
    peer_code = continuation[0] if continuation else ""
    destination = "/admin" if is_owner else "/account"
    if re.fullmatch(r"[a-f0-9]{32}", peer_code):
        destination = f"/admin/peers/authorize?code={peer_code}"
    response = RedirectResponse(url=destination, status_code=302, headers={"Cache-Control": "no-store"})
    set_session_cookie(response, token)
    response.delete_cookie(_ENTRA_TRANSACTION, path="/", secure=True, httponly=True)
    return response


@router.get("/account", response_class=HTMLResponse)
async def member_account(request: Request):
    from ..multitenant import AUTH_ENTRA_OIDC, accessible_workspace_ids

    session = get_current_session(request)
    if session is None:
        return RedirectResponse("/login", status_code=302)
    if session.is_admin:
        return RedirectResponse("/admin", status_code=302)
    engine = get_engine()
    with engine._lock:
        active = engine.conn.execute(
            "SELECT 1 FROM users WHERE id=? AND auth_provider=? AND disabled_at IS NULL",
            (session.user_id, AUTH_ENTRA_OIDC),
        ).fetchone()
        if active is None:
            raise HTTPException(status_code=403, detail="This Entra account has no Hub access")
        workspace_ids = set(accessible_workspace_ids(engine.conn, session.user_id))
        workspace_names = [
            row[1] for row in engine.conn.execute("SELECT id,name FROM workspaces ORDER BY name")
            if row[0] in workspace_ids
        ]
    return templates.TemplateResponse(
        request, "account.html", {"session": session, "workspaces": workspace_names},
        headers={"Cache-Control": "private, no-store"},
    )


# ── Dashboard ──

@router.get("/admin", response_class=HTMLResponse, name="admin_dashboard")
async def dashboard(request: Request, session: AdminSession = Depends(require_admin)):
    engine = get_engine()
    stats = await run_in_threadpool(engine.stats_view)
    config = get_config()

    return templates.TemplateResponse(request, "dashboard.html", {
        "session": session,
        "stats": stats,
        "config": {
            "node_id": config.node_id,
            "node_name": config.node_name,
            "node_role": config.node_role,
        },
        "peers_online": sum(1 for p in _connected_peers.values() if _peer_is_online(p)),
        "peers": _peers_with_status(),
    })


# ── Memories ──

def _json_object(value: Any) -> dict[str, Any]:
    """Decode a SQLite JSON field without letting one malformed row break the UI."""
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        decoded = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _obsidian_record(row: dict[str, Any]) -> dict[str, Any]:
    """Return the safe, read-only projection used by Obsidian admin views."""
    metadata = _json_object(row.get("metadata"))
    frontmatter = metadata.get("frontmatter")
    if not isinstance(frontmatter, dict):
        frontmatter = {}
    return {
        "id": row.get("id", ""),
        "title": row.get("title", ""),
        "workspace": row.get("workspace", ""),
        "timestamp": row.get("timestamp", ""),
        "source_node": row.get("source_node", ""),
        "vault": str(metadata.get("vault") or "unknown"),
        "relative_path": str(metadata.get("relative_path") or ""),
        "project": str(
            frontmatter.get("projeto")
            or frontmatter.get("project")
            or frontmatter.get("workspace")
            or row.get("workspace")
            or "Geral"
        ),
        "status": str(frontmatter.get("status") or "unclassified"),
        "sensitivity": str(
            frontmatter.get("sensibilidade")
            or frontmatter.get("sensitivity")
            or "internal"
        ),
        "missing": bool(metadata.get("missing", False)),
        "managed": bool(metadata.get("exported_by_animus", False)),
    }


def _obsidian_catalog() -> list[dict[str, Any]]:
    engine = get_engine()
    rows = engine.conn.execute(
        "SELECT id, title, workspace, timestamp, source_node, metadata "
        "FROM memories WHERE type = ? ORDER BY timestamp DESC",
        ("obsidian_note",),
    ).fetchall()
    return [_obsidian_record(dict(row)) for row in rows]


def _filter_obsidian(
    notes: list[dict[str, Any]],
    *,
    vault: str = "",
    project: str = "",
    status: str = "",
    sensitivity: str = "",
    q: str = "",
) -> list[dict[str, Any]]:
    query = q.casefold().strip()
    return [
        note
        for note in notes
        if (not vault or note["vault"] == vault)
        and (not project or note["project"] == project)
        and (not status or note["status"] == status)
        and (not sensitivity or note["sensitivity"] == sensitivity)
        and (
            not query
            or query in note["title"].casefold()
            or query in note["relative_path"].casefold()
            or query in note["workspace"].casefold()
        )
    ]


def _obsidian_stats(notes: list[dict[str, Any]]) -> dict[str, Any]:
    def counts(field: str) -> dict[str, int]:
        result: dict[str, int] = {}
        for note in notes:
            value = str(note[field])
            result[value] = result.get(value, 0) + 1
        return dict(sorted(result.items()))

    active = [note for note in notes if not note["missing"]]
    return {
        "total": len(notes),
        "active": len(active),
        "missing": len(notes) - len(active),
        "managed": sum(1 for note in active if note["managed"]),
        "verified": sum(1 for note in active if note["status"] == "verificado"),
        "by_vault": counts("vault"),
        "by_project": counts("project"),
        "by_status": counts("status"),
        "by_sensitivity": counts("sensitivity"),
    }


@router.get("/admin/obsidian", response_class=HTMLResponse, name="admin_obsidian")
async def obsidian_page(
    request: Request,
    page: int = 1,
    vault: str = "",
    project: str = "",
    status: str = "",
    sensitivity: str = "",
    q: str = "",
    session: AdminSession = Depends(require_admin),
):
    page = max(1, page)
    per_page = 50
    catalog = _obsidian_catalog()
    notes = _filter_obsidian(
        catalog,
        vault=vault,
        project=project,
        status=status,
        sensitivity=sensitivity,
        q=q,
    )
    total_pages = max(1, (len(notes) + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page
    return templates.TemplateResponse(request, "obsidian.html", {
        "session": session,
        "stats": await run_in_threadpool(get_engine().stats_view),
        "obsidian_stats": _obsidian_stats(catalog),
        "notes": notes[offset:offset + per_page],
        "total": len(notes),
        "page": page,
        "total_pages": total_pages,
        "vaults": sorted({note["vault"] for note in catalog}),
        "projects": sorted({note["project"] for note in catalog}),
        "statuses": sorted({note["status"] for note in catalog}),
        "sensitivities": sorted({note["sensitivity"] for note in catalog}),
        "filters": {
            "vault": vault,
            "project": project,
            "status": status,
            "sensitivity": sensitivity,
            "q": q,
        },
    })

@router.get("/admin/memories", response_class=HTMLResponse, name="admin_memories")
async def memories_page(
    request: Request,
    page: int = 1,
    mem_type: str = Query("", alias="type"),
    workspace: str = "",
    q: str = "",
    session: AdminSession = Depends(require_admin),
):
    engine = get_engine()
    per_page = 50
    offset = (page - 1) * per_page

    if q:
        # FTS search
        results = engine.search(q, mem_type=mem_type or None, workspace=workspace or None, limit=per_page)
        total = len(results)
        memories = results
    else:
        # Paginated listing
        conditions = []
        params: list[Any] = []
        if mem_type:
            conditions.append("type = ?")
            params.append(mem_type)
        if workspace:
            conditions.append("workspace = ?")
            params.append(workspace)

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        total_row = engine.conn.execute(f"SELECT COUNT(*) as cnt FROM memories {where}", params).fetchone()
        total = total_row["cnt"]

        params_q = list(params) + [per_page, offset]
        rows = engine.conn.execute(
            f"SELECT * FROM memories {where} ORDER BY timestamp DESC LIMIT ? OFFSET ?",
            params_q,
        ).fetchall()
        memories = [dict(r) for r in rows]

    # Enrich rows with theme/session metadata so the template can show a
    # human-readable title instead of "user: ...." or "claude:assistant:...".
    for m in memories:
        try:
            meta = json.loads(m.get("metadata") or "{}")
        except (json.JSONDecodeError, TypeError):
            meta = {}
        m["theme_title"] = (
            meta.get("session_title") or meta.get("theme") or meta.get("name") or ""
        )
        m["memory_kind"] = meta.get("memory_kind") or meta.get("role") or ""
        m["session_id_meta"] = meta.get("session") or ""

    # Get filter options
    types_rows = engine.conn.execute("SELECT DISTINCT type FROM memories ORDER BY type").fetchall()
    ws_rows = engine.conn.execute("SELECT DISTINCT workspace FROM memories WHERE workspace != '' ORDER BY workspace").fetchall()

    stats = await run_in_threadpool(engine.stats_view)
    total_pages = max(1, (total + per_page - 1) // per_page)

    return templates.TemplateResponse(request, "memories.html", {
        "session": session,
        "memories": memories,
        "stats": stats,
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "per_page": per_page,
        "types": [r["type"] for r in types_rows],
        "workspaces": [r["workspace"] for r in ws_rows],
        "filter_type": mem_type,
        "filter_workspace": workspace,
        "search_query": q,
    })


@router.get("/admin/memories/{memory_id}", response_class=HTMLResponse, name="admin_memory_detail")
async def memory_detail(
    request: Request,
    memory_id: str,
    session: AdminSession = Depends(require_admin),
):
    engine = get_engine()
    row = engine.conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Memory not found")

    memory = dict(row)
    # Parse JSON fields for display
    try:
        memory["metadata_parsed"] = json.loads(memory.get("metadata", "{}"))
    except (json.JSONDecodeError, TypeError):
        memory["metadata_parsed"] = {}
    try:
        memory["tags_parsed"] = json.loads(memory.get("tags", "[]"))
    except (json.JSONDecodeError, TypeError):
        memory["tags_parsed"] = []

    return templates.TemplateResponse(request, "memory_detail.html", {
        "session": session,
        "memory": memory,
    })


# ── Sessions: reconstruct conversations as a coherent transcript ──

@router.get("/admin/sessions", response_class=HTMLResponse, name="admin_sessions")
async def sessions_index(
    request: Request,
    session: AdminSession = Depends(require_admin),
    workspace: str | None = None,
):
    """List every distinct Copilot session, biggest first."""
    engine = get_engine()
    where = ""
    params: list[Any] = []
    if workspace:
        where = "AND workspace = ?"
        params.append(workspace)
    rows = engine.conn.execute(
        f"""
        SELECT
            json_extract(metadata, '$.session') as session_id,
            workspace,
            source_node,
            -- type column gets renamed so {{{{ s.type }}}} in templates remains
            -- the per-row memory type column. We expose it as ``mem_type`` to
            -- keep the language-of-the-domain ("session type") consistent with
            -- the graph endpoint.
            MAX(type) as mem_type,
            COUNT(*) as turn_count,
            MIN(timestamp) as first_seen,
            MAX(timestamp) as last_seen,
            COALESCE(
                MAX(json_extract(metadata, '$.session_title')),
                MAX(CASE WHEN json_extract(metadata, '$.role') = 'user'
                         THEN title END)
            ) as session_title
        FROM memories
        WHERE json_extract(metadata, '$.session') IS NOT NULL {where}
        GROUP BY session_id, workspace, source_node
        ORDER BY last_seen DESC
        LIMIT 500
        """,
        params,
    ).fetchall()
    sessions = []
    for r in rows:
        d = dict(r)
        # Normalize the title: drop "transcript:role:" / "claude:role:" prefixes
        # so the list shows the actual chat subject.
        title = d.get("session_title") or ""
        for prefix in ("transcript:", "claude:"):
            if title.startswith(prefix):
                title = title.split(":", 2)[-1]
                break
        d["display_title"] = title.strip().splitlines()[0][:120] if title else ""
        d["is_claude"] = (d.get("mem_type") or "").startswith("claude_")
        sessions.append(d)
    workspaces_rows = engine.conn.execute(
        "SELECT DISTINCT workspace FROM memories WHERE workspace IS NOT NULL "
        "AND workspace != '' ORDER BY workspace"
    ).fetchall()
    return templates.TemplateResponse(request, "sessions.html", {
        "session": session,
        "sessions": sessions,
        "workspaces": [w["workspace"] for w in workspaces_rows],
        "filter_workspace": workspace,
    })


@router.get("/admin/sessions/{session_id}", response_class=HTMLResponse, name="admin_session_detail")
async def session_detail(
    request: Request,
    session_id: str,
    session: AdminSession = Depends(require_admin),
):
    """Render every turn of one Copilot session in chronological order."""
    engine = get_engine()
    rows = engine.conn.execute(
        """
        SELECT * FROM memories
        WHERE json_extract(metadata, '$.session') = ?
        ORDER BY COALESCE(sequence, 0), timestamp
        """,
        (session_id,),
    ).fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail="Session not found")
    turns: list[dict] = []
    for r in rows:
        d = dict(r)
        try:
            d["metadata_parsed"] = json.loads(d.get("metadata") or "{}")
        except (json.JSONDecodeError, TypeError):
            d["metadata_parsed"] = {}
        turns.append(d)
    # Derive a human-readable chat title: prefer ``metadata.session_title`` if
    # the collector already stamped it; otherwise fall back to the first
    # user turn's text (stripping the ``role:`` prefix the collectors prepend).
    session_title = ""
    for t in turns:
        st = t["metadata_parsed"].get("session_title")
        if st:
            session_title = st
            break
    if not session_title:
        for t in turns:
            if t["metadata_parsed"].get("role") == "user":
                raw = t.get("title") or t.get("content") or ""
                for prefix in ("transcript:user:", "claude:user:"):
                    if raw.startswith(prefix):
                        raw = raw[len(prefix):]
                session_title = raw.strip().splitlines()[0][:160] if raw else ""
                break

    summary = {
        "session_id": session_id,
        "workspace": turns[0].get("workspace"),
        "source_node": turns[0].get("source_node"),
        "first_seen": turns[0].get("timestamp"),
        "last_seen": turns[-1].get("timestamp"),
        "turn_count": len(turns),
        "session_title": session_title,
        "is_claude": (turns[0].get("type") or "").startswith("claude_"),
    }
    return templates.TemplateResponse(request, "session_detail.html", {
        "session": session,
        "summary": summary,
        "turns": turns,
    })


# ── Neural Map: workspace × session graph ──

@router.get("/admin/graph", response_class=HTMLResponse, name="admin_graph")
async def graph_view(
    request: Request,
    session: AdminSession = Depends(require_admin),
):
    return templates.TemplateResponse(request, "graph.html", {"session": session})


@router.get("/admin/api/graph", name="admin_graph_data")
async def graph_data(
    session: AdminSession = Depends(require_admin),
    min_turns: int = 5,
):
    """Return nodes + edges for the Neural Map.

    Nodes:
      - one per workspace (``group="workspace"``) — anchors all chats from
        the same project
      - one per chat session with ≥ ``min_turns`` turns. Two flavors:
        Copilot Chat sessions (``group="session"``) and Claude Code sessions
        (``group="claude_session"``). The label is the human-readable chat
        title (first user prompt or session_title metadata) instead of an
        opaque UUID.
      - one per Claude Code auto-memory file (``group="memory"``) — the
        ``description`` from the file's frontmatter becomes the theme label,
        and the ``metadata.type`` (user / feedback / project / reference)
        becomes a secondary sub-group for color-coding.
    Edges:
      - workspace → session  (containment)
      - workspace → memory   (containment)
      - session ↔ session when they share ≥2 tags (cross-pollination)
      - memory ↔ session when the memory's name/theme appears in the session's
        first-user-prompt title (memory was likely written from that chat)
    """
    engine = get_engine()
    sess_rows = engine.conn.execute(
        """
        SELECT
            json_extract(metadata, '$.session') as session_id,
            workspace,
            type as mem_type,
            COUNT(*) as turn_count,
            MIN(timestamp) as first_seen,
            MAX(timestamp) as last_seen,
            -- First non-empty session_title wins; falls back to title text.
            COALESCE(
                MAX(json_extract(metadata, '$.session_title')),
                MAX(CASE WHEN json_extract(metadata, '$.role') = 'user'
                         THEN title END)
            ) as session_title
        FROM memories
        WHERE json_extract(metadata, '$.session') IS NOT NULL
        GROUP BY session_id, workspace, mem_type
        HAVING turn_count >= ?
        ORDER BY turn_count DESC
        """,
        (min_turns,),
    ).fetchall()

    def _clean_title(raw: str | None, fallback: str) -> str:
        if not raw:
            return fallback
        t = raw
        # Strip the "transcript:role:" / "claude:role:" prefixes the
        # collectors prepend so the node label reads like a human chat title.
        for prefix in ("transcript:", "claude:"):
            if t.startswith(prefix):
                t = t.split(":", 2)[-1]
                break
        return t.strip().splitlines()[0][:60] or fallback

    workspaces: dict[str, int] = {}
    sessions: list[dict] = []
    seen_sessions: set[str] = set()
    for r in sess_rows:
        sid = r["session_id"]
        if sid in seen_sessions:
            # Same session was recorded under multiple workspaces (e.g.
            # workspace was reset between turns). Skip the duplicate;
            # the first occurrence wins because rows are ordered by turn_count DESC.
            continue
        seen_sessions.add(sid)
        ws = r["workspace"] or "(unscoped)"
        workspaces[ws] = workspaces.get(ws, 0) + r["turn_count"]
        is_claude = (r["mem_type"] or "").startswith("claude_")
        title = _clean_title(r["session_title"], (sid or "")[:8])
        sessions.append({
            "id": f"s:{sid}",
            "label": title,
            "title": (
                f"{'Claude Code' if is_claude else 'Copilot'} session\\n"
                f"{title}\\n"
                f"Workspace: {ws}\\n"
                f"Turns: {r['turn_count']}\\n"
                f"{(r['first_seen'] or '')[:19]} → {(r['last_seen'] or '')[:19]}"
            ),
            "value": r["turn_count"],
            "group": "claude_session" if is_claude else "session",
            "workspace": ws,
            "session_id": sid,
            "_title_lc": title.lower(),
        })

    # Claude auto-memory files become their own thematic anchors.
    memory_rows = engine.conn.execute(
        """
        SELECT id, workspace, title, metadata, timestamp
        FROM memories
        WHERE type = 'claude_memory'
        ORDER BY timestamp DESC
        """
    ).fetchall()
    memories_nodes: list[dict] = []
    for r in memory_rows:
        try:
            meta = json.loads(r["metadata"] or "{}")
        except (json.JSONDecodeError, TypeError):
            meta = {}
        if meta.get("is_index"):
            continue  # Skip MEMORY.md — it's an index, not a thematic anchor.
        kind = (meta.get("memory_kind") or "memory").lower()
        theme = (meta.get("theme") or "").strip()
        name = (meta.get("name") or r["title"] or "").strip()
        label = name or theme[:40] or "memory"
        ws = r["workspace"] or "(unscoped)"
        workspaces.setdefault(ws, 0)
        memories_nodes.append({
            "id": f"m:{r['id']}",
            "label": label,
            "title": (
                f"Auto-memory: {name}\\n"
                f"Kind: {kind}\\n"
                f"{theme}\\n"
                f"Workspace: {ws}"
            ),
            "value": 1,
            "group": "memory",
            "memory_kind": kind,
            "theme": theme,
            "workspace": ws,
            "_label_lc": (label + " " + theme).lower(),
        })

    nodes: list[dict] = []
    edges: list[dict] = []
    for ws, total in workspaces.items():
        nodes.append({
            "id": f"w:{ws}",
            "label": ws,
            "title": f"Workspace {ws}\\nTotal turns: {total}",
            "value": max(total, 1),
            "group": "workspace",
        })
    for s in sessions:
        # Strip our internal helper field from the response payload.
        nodes.append({k: v for k, v in s.items() if not k.startswith("_")})
        edges.append({
            "from": f"w:{s['workspace']}",
            "to": s["id"],
            "color": {"opacity": 0.25},
            "width": 1,
        })
    for m in memories_nodes:
        nodes.append({k: v for k, v in m.items() if not k.startswith("_")})
        edges.append({
            "from": f"w:{m['workspace']}",
            "to": m["id"],
            "color": {"opacity": 0.2},
            "dashes": [2, 4],
            "width": 1,
        })

    # Tag-based edges between sessions in different workspaces (cross-pollination).
    # Aggregate top tags per session, then connect pairs sharing ≥2 tags.
    tag_rows = engine.conn.execute(
        """
        SELECT json_extract(metadata, '$.session') as sid,
               tags
        FROM memories
        WHERE json_extract(metadata, '$.session') IS NOT NULL
          AND tags IS NOT NULL AND tags != '[]'
        """
    ).fetchall()
    from collections import defaultdict
    tags_per_session: dict[str, set[str]] = defaultdict(set)
    for tr in tag_rows:
        try:
            tag_list = json.loads(tr["tags"])
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(tag_list, list):
            tags_per_session[tr["sid"]].update(t for t in tag_list if isinstance(t, str))

    # Cross-pollination edges. Origin tags (``claude``, ``copilot``,
    # ``claude-memory``) are stamped on every session of the matching source,
    # so they would create a dense intra-source web while saying nothing
    # about topic overlap. We strip them before counting shared tags so the
    # ≥2-tags rule continues to mean "same two topics" — the original intent.
    _GENERIC_TAGS = {"claude", "copilot", "claude-memory"}
    sess_ids = [s["session_id"] for s in sessions]
    for i, a in enumerate(sess_ids):
        for b in sess_ids[i + 1:]:
            shared = (tags_per_session[a] & tags_per_session[b]) - _GENERIC_TAGS
            if len(shared) >= 2:
                edges.append({
                    "from": f"s:{a}",
                    "to": f"s:{b}",
                    "color": {"color": "#c8a84e", "opacity": 0.5},
                    "width": min(4, len(shared) / 2),
                    "title": f"Shared tags: {', '.join(sorted(shared))}",
                    "dashes": True,
                })

    # Memory ↔ session lineage: when a memory's name or theme text appears in
    # a session's title we link them — the memory was almost certainly written
    # from (or about) that conversation.
    for m in memories_nodes:
        name_tokens = [
            tok for tok in m["_label_lc"].replace("-", " ").split()
            if len(tok) >= 4
        ]
        if not name_tokens:
            continue
        for s in sessions:
            hits = sum(1 for tok in name_tokens if tok in s["_title_lc"])
            if hits >= 2 or (hits == 1 and len(name_tokens) == 1):
                edges.append({
                    "from": m["id"],
                    "to": s["id"],
                    "color": {"color": "#00ff88", "opacity": 0.45},
                    "width": 1,
                    "title": f"Memory references session ({hits} tokens matched)",
                    "dashes": [4, 2],
                })

    return {"nodes": nodes, "edges": edges}


@router.get("/admin/api/memories/{memory_id}/related", name="admin_memory_related")
async def memory_related(
    memory_id: str,
    session: AdminSession = Depends(require_admin),
):
    """Sibling memories: previous/next turn in the session, and a few neighbours."""
    engine = get_engine()
    row = engine.conn.execute(
        "SELECT * FROM memories WHERE id = ?", (memory_id,)
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Memory not found")
    try:
        meta = json.loads(row["metadata"] or "{}")
    except (json.JSONDecodeError, TypeError):
        meta = {}
    session_id = meta.get("session")
    if not session_id:
        return {"session_id": None, "prev": None, "next": None, "siblings": []}

    seq = row["sequence"] if row["sequence"] is not None else 0
    prev_row = engine.conn.execute(
        """
        SELECT id, title, sequence, json_extract(metadata, '$.role') as role
        FROM memories
        WHERE json_extract(metadata, '$.session') = ?
          AND COALESCE(sequence, 0) < ?
        ORDER BY COALESCE(sequence, 0) DESC LIMIT 1
        """,
        (session_id, seq),
    ).fetchone()
    next_row = engine.conn.execute(
        """
        SELECT id, title, sequence, json_extract(metadata, '$.role') as role
        FROM memories
        WHERE json_extract(metadata, '$.session') = ?
          AND COALESCE(sequence, 0) > ?
        ORDER BY COALESCE(sequence, 0) ASC LIMIT 1
        """,
        (session_id, seq),
    ).fetchone()
    sibling_rows = engine.conn.execute(
        """
        SELECT id, title, sequence, json_extract(metadata, '$.role') as role
        FROM memories
        WHERE json_extract(metadata, '$.session') = ? AND id != ?
        ORDER BY ABS(COALESCE(sequence, 0) - ?) ASC
        LIMIT 12
        """,
        (session_id, memory_id, seq),
    ).fetchall()
    return {
        "session_id": session_id,
        "prev": dict(prev_row) if prev_row else None,
        "next": dict(next_row) if next_row else None,
        "siblings": [dict(r) for r in sibling_rows],
    }


@router.delete("/admin/api/memories/{memory_id}")
async def delete_memory(
    memory_id: str,
    session: AdminSession = Depends(require_admin),
):
    engine = get_engine()
    await run_in_threadpool(engine.delete_memory, memory_id)
    return {"status": "deleted", "id": memory_id}


# ── Search (Eagle Vision) ──

@router.get("/admin/search", response_class=HTMLResponse, name="admin_search")
async def search_page(
    request: Request,
    q: str = "",
    session: AdminSession = Depends(require_admin),
):
    engine = get_engine()
    results = []
    if q:
        results = engine.search(q, limit=50)

    return templates.TemplateResponse(request, "search.html", {
        "session": session,
        "query": q,
        "results": results,
    })


# ── Peers ──

@router.get("/admin/peers", response_class=HTMLResponse, name="admin_peers")
async def peers_page(
    request: Request,
    session: AdminSession = Depends(require_admin),
):
    engine = get_engine()
    config = get_config()
    # Get peer stats from memories
    peer_stats = engine.conn.execute("""
        SELECT source_node, COUNT(*) as mem_count,
               MAX(timestamp) as last_activity,
               COUNT(DISTINCT workspace) as workspaces,
               COUNT(DISTINCT type) as types
        FROM memories
        GROUP BY source_node
        ORDER BY last_activity DESC
    """).fetchall()

    # Merge connected peers and historical stats
    connected = _peers_with_status()
    historical = [dict(r) for r in peer_stats]

    # Public hub URL preferred (falls back to request host)
    hub_url = config.hub_url or f"https://{request.url.netloc}"
    registry = config.server_peer_keys_file
    node_ids = []
    registry_unavailable = False
    owner_engine = _peer_owner_engine(request, session)
    if registry is not None:
        try:
            node_ids = await run_in_threadpool(provisioned_peer_ids, Path(registry))
        except (OSError, ValueError, TypeError):
            registry_unavailable = True
        if owner_engine is not None and not registry_unavailable:
            from .peer_enrollment import managed_peer_ids

            managed_ids = await run_in_threadpool(managed_peer_ids, owner_engine, session.user_id)
            node_ids = sorted(set(node_ids).union(managed_ids))

    return templates.TemplateResponse(request, "peers.html", {
        "session": session,
        "peers_online": sum(1 for p in connected if p["online"]),
        "peer_stats": connected,
        "historical_peers": historical,
        "hub_url": hub_url,
        "per_node_keys": registry is not None,
        "provisioned_node_ids": node_ids,
        "registry_unavailable": registry_unavailable,
        "can_create_peer": owner_engine is not None and not registry_unavailable,
        "peer_creation_requires_sso": registry is not None and owner_engine is None and _entra_available(request),
    })


def _peer_owner_engine(request: Request, session: AdminSession):
    if not _entra_available(request) or session.user_id != DEFAULT_USER_ID:
        return None
    from .connector_api import _require_owner

    try:
        return _require_owner(request, session)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        return None


_WINDOWS_SETUP_DIR = Path("/opt/animus-peer-setup")


def _windows_setup_artifact() -> tuple[Path, str] | None:
    directory = _WINDOWS_SETUP_DIR
    artifact = directory / "AnimusPeerSetup.exe"
    try:
        digest = (directory / "AnimusPeerSetup.sha256").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        digest = ""
    if not artifact.is_file() or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
        return None
    return artifact, digest


@router.get("/admin/api/peers/setup.exe", include_in_schema=False)
async def peer_setup_exe(request: Request, session: AdminSession = Depends(require_admin)):
    if _peer_owner_engine(request, session) is None:
        raise HTTPException(status_code=403, detail="Sign in as the Datano Hub owner")
    setup = _windows_setup_artifact()
    if setup is None:
        raise HTTPException(status_code=503, detail="Windows installer unavailable on this Hub")
    artifact, digest = setup
    return FileResponse(
        artifact, filename=artifact.name, media_type="application/octet-stream",
        headers={"Cache-Control": "private, no-store", "X-Animus-Package-SHA256": digest},
    )


@router.post("/admin/api/peers/secret", name="admin_reveal_secret")
async def reveal_secret(
    request: Request,
    node_id: str | None = None,
    session: AdminSession = Depends(require_admin),
):
    """Reveal a credential after an explicit request from an administrator."""
    config = get_config()
    identity = _require_peer_id(node_id, config) if config.server_peer_keys_file is not None else "admin-provisioning"
    return JSONResponse(
        {"secret": _provisioned_peer_secret(request, session, identity)},
        headers={"Cache-Control": "no-store"},
    )


# ── Peer installer kit (self-contained ZIP) ──

_INSTALLER_KIT_DIR = Path(__file__).parent / "installer_kit"
# Files copied into the ZIP. Each goes through {{PLACEHOLDER}} substitution.
_INSTALLER_KIT_FILES = (
    "peer.env",
    "bootstrap.py",
    "install.sh",
    "install.ps1",
    "install.bat",
    "COPILOT.md",
    "README.md",
)
# Files that should be marked executable in the ZIP (POSIX mode 0o755).
_INSTALLER_KIT_EXEC = {"install.sh"}


class _ZipOutput:
    """Unseekable ZIP sink with at most one streamed chunk buffered."""

    def __init__(self):
        self.pending = bytearray()

    def write(self, data):
        self.pending.extend(data)
        return len(data)

    def flush(self):
        pass

    def take(self) -> bytes:
        chunk = bytes(self.pending)
        self.pending.clear()
        return chunk


def _safe_peer_value(value: str | None, fallback: str) -> str:
    """Keep peer-derived values safe for env files, ZIP paths and filenames."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (value or "").strip())
    return cleaned.strip(".-")[:80] or fallback


def _provisioned_ids(config) -> list[str]:
    """Node IDs the Hub operator provisioned (empty when the registry
    is not configured)."""
    registry = config.server_peer_keys_file
    if registry is None:
        return []
    try:
        return provisioned_peer_ids(Path(registry))
    except (OSError, ValueError, TypeError):
        return []


def _require_peer_id(node_id: str | None, config=None) -> str:
    if not node_id:
        detail = "Enter the exact Node ID provisioned by the Hub operator."
        if config is not None:
            ids = _provisioned_ids(config)
            if ids:
                detail += " Provisioned nodes: " + ", ".join(ids)
        raise HTTPException(status_code=400, detail=detail)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", node_id):
        raise HTTPException(status_code=400, detail="Invalid Node ID. Use the exact provisioned identifier.")
    return node_id


def _provisioned_peer_secret(request: Request, session: AdminSession | None, node_id: str) -> str:
    config = get_config()
    try:
        secret = peer_secret(config, node_id)
    except (OSError, ValueError, TypeError):
        raise HTTPException(status_code=503, detail="Peer credential registry unavailable. Contact the Hub operator.") from None
    if secret:
        return secret
    if session is not None:
        owner_engine = _peer_owner_engine(request, session)
        if owner_engine is not None:
            from .peer_enrollment import managed_peer_key

            managed_key = managed_peer_key(owner_engine, node_id, user_id=session.user_id)
            if managed_key:
                return managed_key
    ids = _provisioned_ids(config)
    detail = (
        "This Node ID has no enabled key. Ask the Hub operator to provision or enable it."
        if config.server_peer_keys_file is not None
        else "The Hub has no configured shared key. Contact the Hub operator."
    )
    if ids:
        detail += " Provisioned nodes: " + ", ".join(ids)
    raise HTTPException(status_code=409, detail=detail)


def _installer_response(
    request: Request, node_id: str, node_name: str, os_name: str = "", *,
    session: AdminSession | None = None, peer_key: str | None = None,
) -> StreamingResponse:
    """Render the idempotent install/update kit for one resolved peer."""
    config = get_config()
    secret = peer_key or _provisioned_peer_secret(request, session, node_id)
    windows_setup = (
        _windows_setup_artifact() if session is not None and _peer_owner_engine(request, session) is not None else None
    )
    if not _INSTALLER_KIT_DIR.is_dir():
        raise HTTPException(status_code=500, detail="installer_kit templates missing")

    hub_url = config.hub_url or f"https://{request.url.netloc}"
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    substitutions = {
        "{{HUB_URL}}": hub_url,
        "{{SECRET}}": secret,
        "{{CF_ACCESS_CLIENT_ID}}": config.cf_access_client_id,
        "{{CF_ACCESS_CLIENT_SECRET}}": config.cf_access_client_secret,
        "{{NODE_ID}}": node_id,
        "{{NODE_NAME}}": node_name,
        "{{OS_NAME}}": _safe_peer_value(os_name, "unknown"),
        "{{GENERATED_AT}}": generated_at,
    }

    def render(body: str) -> str:
        for key, val in substitutions.items():
            body = body.replace(key, val)
        return body

    def archive_chunks():
        output = _ZipOutput()
        now = datetime.now(timezone.utc).timetuple()[:6]
        with zipfile.ZipFile(output, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fname in _INSTALLER_KIT_FILES:
                src = _INSTALLER_KIT_DIR / fname
                if not src.is_file():
                    logger.warning("installer_kit: missing %s", src)
                    continue
                # A flat ZIP keeps the EXE and its private configuration together.
                info = zipfile.ZipInfo(fname, date_time=now)
                info.compress_type = zipfile.ZIP_DEFLATED
                mode = 0o755 if fname in _INSTALLER_KIT_EXEC else 0o644
                info.external_attr = mode << 16
                body = render(src.read_text(encoding="utf-8"))
                # Windows PowerShell 5 requires a BOM for UTF-8 scripts.
                encoding = "utf-8-sig" if src.suffix.lower() == ".ps1" else "utf-8"
                zf.writestr(info, body.encode(encoding))
                yield output.take()
            if windows_setup:
                executable, digest = windows_setup
                info = zipfile.ZipInfo(executable.name, date_time=now)
                info.file_size = executable.stat().st_size
                # The EXE already embeds compressed archives. Stream it as-is.
                with executable.open("rb") as source, zf.open(info, mode="w") as target:
                    while chunk := source.read(1024 * 1024):
                        target.write(chunk)
                        yield output.take()
                zf.writestr("AnimusPeerSetup.sha256", digest + "\n")
                yield output.take()
        yield output.take()

    return StreamingResponse(
        archive_chunks(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="animus-peer-{node_id}.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/admin/api/peers/installer.zip", name="admin_installer_zip")
@router.head("/admin/api/peers/installer.zip", include_in_schema=False)
async def installer_zip(
    request: Request,
    node_name: str | None = None,
    node_id: str | None = None,
    session: AdminSession = Depends(require_admin),
):
    """Build a customized peer installer ZIP with pre-baked hub URL, HMAC
    secret, node id and node name. Known IDs reuse their registered identity."""
    raw_id = node_id or str(uuid.uuid4())[:12]
    if get_config().server_peer_keys_file is not None:
        nid = _require_peer_id(node_id, get_config())
    else:
        nid = _safe_peer_value(raw_id, str(uuid.uuid4())[:12])
    known = _connected_peers.get(nid, {})
    raw_name = node_name or known.get("node_name") or known.get("hostname")
    nname = _safe_peer_value(raw_name, f"peer-{nid}")
    if request.method == "HEAD":
        _provisioned_peer_secret(request, session, nid)
        return JSONResponse(None, status_code=204, headers={"Cache-Control": "no-store"})
    return _installer_response(request, nid, nname, str(known.get("os_name") or ""), session=session)


# ── Settings ──

@router.get("/admin/settings", response_class=HTMLResponse, name="admin_settings")
async def settings_page(
    request: Request,
    session: AdminSession = Depends(require_admin),
):
    config = get_config()
    # Safe config display (mask secrets)
    safe_config = {}
    for key, val in config.model_dump().items():
        if any(s in key.lower() for s in ("secret", "token", "password", "key")):
            safe_config[key] = (str(val)[:8] + "••••••••") if val else "(empty)"
        else:
            safe_config[key] = str(val)

    return templates.TemplateResponse(request, "settings.html", {
        "session": session,
        "config": safe_config,
    })


# ── Admin API endpoints ──

@router.get("/admin/api/obsidian/stats")
async def admin_obsidian_stats(session: AdminSession = Depends(require_admin)):
    return _obsidian_stats(_obsidian_catalog())


@router.get("/admin/api/obsidian/notes")
async def admin_obsidian_notes(
    offset: int = 0,
    limit: int = 50,
    vault: str = "",
    project: str = "",
    status: str = "",
    sensitivity: str = "",
    q: str = "",
    session: AdminSession = Depends(require_admin),
):
    offset = max(0, offset)
    limit = min(max(1, limit), 200)
    notes = _filter_obsidian(
        _obsidian_catalog(),
        vault=vault,
        project=project,
        status=status,
        sensitivity=sensitivity,
        q=q,
    )
    return {"total": len(notes), "offset": offset, "limit": limit, "notes": notes[offset:offset + limit]}

@router.get("/admin/api/stats")
async def admin_stats(session: AdminSession = Depends(require_admin)):
    engine = get_engine()
    try:
        stats = await run_in_threadpool(engine.get_stats)
    except StatsUnavailable as exc:
        return JSONResponse(status_code=503, content=exc.payload(), headers={"Retry-After": "30"})
    stats["peers_online"] = sum(1 for p in _connected_peers.values() if _peer_is_online(p))
    return stats


@router.get("/admin/api/timeline")
async def admin_timeline(
    days: int = 7,
    session: AdminSession = Depends(require_admin),
):
    engine = get_engine()
    rows = engine.conn.execute("""
        SELECT date(timestamp) as day, type, COUNT(*) as cnt
        FROM memories
        GROUP BY date(timestamp), type
        ORDER BY day DESC
        LIMIT ?
    """, (days * 10,)).fetchall()
    return {"timeline": [dict(r) for r in rows]}
