"""One-time Datano sign-in and browser approval for native peers."""

import hashlib
import re
import secrets
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from ..multitenant import AUTH_ENTRA_OIDC, DEFAULT_INSTANCE_ID, DEFAULT_USER_ID, user_for_node, log_audit
from .admin_auth import AdminSession, get_current_admin, get_current_session, require_admin
from .admin_routes import _entra_available, templates
from .app import get_config, get_engine
from .connector_api import _require_owner
from .instances import peer_secret_for_instance
from .peer_keys import reserved_peer_ids

router = APIRouter()
_TTL_SECONDS = 600
_NO_STORE = {"Cache-Control": "no-store"}

_ACTIVE_PEER_KEYS = (
    " FROM account_peer_keys k JOIN users u ON u.id = k.user_id"
    " JOIN node_users n ON n.node_id = k.node_id AND n.user_id = k.user_id"
    " WHERE n.instance_id = ? AND u.disabled_at IS NULL"
)


def managed_peer_key(engine, node_id: str, *, user_id: str | None = None) -> str:
    with engine._lock:
        row = engine.conn.execute(
            "SELECT k.secret" + _ACTIVE_PEER_KEYS + " AND k.node_id = ? AND (? IS NULL OR k.user_id = ?)",
            (DEFAULT_INSTANCE_ID, node_id, user_id, user_id),
        ).fetchone()
    return row[0] if row else ""


def managed_peer_ids(engine, user_id: str) -> list[str]:
    with engine._lock:
        rows = engine.conn.execute(
            "SELECT k.node_id" + _ACTIVE_PEER_KEYS + " AND k.user_id = ?",
            (DEFAULT_INSTANCE_ID, user_id),
        ).fetchall()
    return [row[0] for row in rows]


class CreatePeer(BaseModel):
    node_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@router.post("/admin/api/peers")
def create_peer(request: Request, data: CreatePeer, session: AdminSession = Depends(require_admin)):
    """Reserve a new identity and generate its key without modifying operator files."""
    _configured(request)
    engine = _require_owner(request, session)
    hub_origin = urlsplit(get_config().entra_redirect_uri).netloc
    if request.headers.get("origin") != f"https://{hub_origin}":
        raise HTTPException(status_code=403, detail="Invalid creation origin")
    try:
        reserved = reserved_peer_ids(get_config().server_peer_keys_file)
    except (OSError, ValueError, TypeError):
        raise HTTPException(status_code=503, detail="Peer credential registry unavailable") from None
    node_id = data.node_id
    if node_id in reserved:
        raise HTTPException(status_code=409, detail="This Node ID is reserved. Choose a new one.")

    with engine._lock, engine.conn:
        existing = engine.conn.execute(
            "SELECT 1" + _ACTIVE_PEER_KEYS + " AND k.user_id = ? AND k.node_id = ?",
            (DEFAULT_INSTANCE_ID, session.user_id, node_id),
        ).fetchone()
        if existing:
            return JSONResponse({"node_id": node_id}, headers=_NO_STORE)
        used = engine.conn.execute(
            "SELECT 1 FROM node_users WHERE instance_id = ? AND node_id = ?"
            " UNION ALL SELECT 1 FROM account_peer_keys WHERE node_id = ?"
            " UNION ALL SELECT 1 FROM memories WHERE source_node = ? LIMIT 1",
            (DEFAULT_INSTANCE_ID, node_id, node_id, node_id),
        ).fetchone()
        if used:
            raise HTTPException(status_code=409, detail="This Node ID is already in use. Choose a new one.")
        engine.conn.execute(
            "INSERT INTO node_users (instance_id,node_id,user_id) VALUES (?, ?, ?)",
            (DEFAULT_INSTANCE_ID, node_id, session.user_id),
        )
        engine.conn.execute(
            "INSERT INTO account_peer_keys (node_id,user_id,secret) VALUES (?, ?, ?)",
            (node_id, session.user_id, secrets.token_urlsafe(48)),
        )
        log_audit(engine.conn, session.user_id, "peer.account.create", detail=node_id)
    return JSONResponse({"node_id": node_id}, status_code=201, headers=_NO_STORE)


class PeerLoginStart(BaseModel):
    node_id: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,128}$")
    node_name: str = Field(default="", max_length=128)


class PeerLoginPoll(BaseModel):
    poll_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


def _poll_hash(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _configured(request: Request):
    if not _entra_available(request):
        raise HTTPException(status_code=404, detail="Datano peer sign-in is unavailable")
    return get_engine()


@router.post("/api/peers/login/start")
async def start_peer_login(request: Request, data: PeerLoginStart):
    return start_peer_approval(request, data.node_id, data.node_name, purpose="enrollment")


def start_peer_approval(request: Request, node_id: str, node_name: str = "", *, purpose: str):
    engine = _configured(request)
    code = secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with engine._lock, engine.conn:
        engine.conn.execute("DELETE FROM peer_login_requests WHERE expires_at <= ?", (now,))
        if engine.conn.execute("SELECT COUNT(*) FROM peer_login_requests").fetchone()[0] >= 1000:
            raise HTTPException(status_code=429, detail="Too many pending requests")
        engine.conn.execute(
            "INSERT INTO peer_login_requests (code,poll_hash,node_id,node_name,expires_at,purpose)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (code, _poll_hash(token), node_id, node_name, now + _TTL_SECONDS, purpose),
        )
    origin = urlsplit(get_config().entra_redirect_uri).netloc
    return JSONResponse({
        "verification_uri": f"https://{origin}/admin/peers/authorize?code={code}",
        "poll_token": token, "expires_in": _TTL_SECONDS, "interval": 3,
    }, headers=_NO_STORE)


def _signed_in_account(request: Request, code: str):
    if not re.fullmatch(r"[a-f0-9]{32}", code):
        raise HTTPException(status_code=404, detail="Unknown peer authorization")
    engine = _configured(request)
    session = get_current_session(request)
    if session is None or not session.user_id:
        return engine, None
    if session.is_admin:
        _require_owner(request, session)
    else:
        with engine._lock:
            active = engine.conn.execute(
                "SELECT 1 FROM users WHERE id=? AND auth_provider=? AND disabled_at IS NULL",
                (session.user_id, AUTH_ENTRA_OIDC),
            ).fetchone()
        if active is None:
            raise HTTPException(status_code=403, detail="This Entra account has no Hub access")
    return engine, session


@router.get("/admin/peers/authorize", response_class=HTMLResponse)
async def authorize_peer_page(request: Request, code: str):
    engine, session = _signed_in_account(request, code)
    if session is None:
        return RedirectResponse(f"/login/entra?peer_code={code}", status_code=302, headers=_NO_STORE)
    with engine._lock:
        pending = engine.conn.execute(
            "SELECT node_id,node_name,approved_user,purpose FROM peer_login_requests WHERE code=? AND expires_at>?",
            (code, int(time.time())),
        ).fetchone()
        if pending and not session.is_admin and user_for_node(
            engine.conn, instance_id=DEFAULT_INSTANCE_ID, node_id=pending["node_id"],
        ) != session.user_id:
            raise HTTPException(status_code=403, detail="This peer is not assigned to your account")
    if not pending:
        raise HTTPException(status_code=404, detail="Peer authorization expired")
    return templates.TemplateResponse(request, "peer_enrollment.html", {
        "session": session, "code": code, "peer": dict(pending),
    }, headers=_NO_STORE)


@router.post("/admin/peers/authorize")
async def approve_peer(request: Request):
    form = await request.form(max_files=0, max_fields=2)
    code = str(form.get("code", ""))
    engine, session = _signed_in_account(request, code)
    if session is None:
        raise HTTPException(status_code=403, detail="Sign in to Datano to approve")
    origin = urlsplit(get_config().entra_redirect_uri).netloc
    if request.headers.get("origin") != f"https://{origin}":
        raise HTTPException(status_code=403, detail="Invalid approval origin")
    with engine._lock, engine.conn:
        pending = engine.conn.execute(
            "SELECT node_id, approved_user, purpose FROM peer_login_requests WHERE code=? AND expires_at>?",
            (code, int(time.time())),
        ).fetchone()
        if not pending:
            raise HTTPException(status_code=404, detail="Peer authorization expired")
        node_id, approved, purpose = pending
        current = user_for_node(engine.conn, instance_id=DEFAULT_INSTANCE_ID, node_id=node_id)
        if not session.is_admin and current != session.user_id:
            raise HTTPException(status_code=403, detail="This peer is not assigned to your account")
        if current and current != session.user_id:
            raise HTTPException(status_code=409, detail="This peer belongs to another user")
        if not approved and purpose == "bootstrap":
            engine.conn.execute(
                "UPDATE peer_login_requests SET approved_user=? WHERE code=?", (session.user_id, code),
            )
            log_audit(engine.conn, session.user_id, "peer.bootstrap.approve", detail=node_id)
            return RedirectResponse(f"/admin/peers/authorize?code={code}", status_code=303, headers=_NO_STORE)
        if not approved:
            legacy = peer_secret_for_instance(get_config(), DEFAULT_INSTANCE_ID, node_id)
            engine.conn.execute(
                "INSERT OR IGNORE INTO node_users (instance_id,node_id,user_id) VALUES (?, ?, ?)",
                (DEFAULT_INSTANCE_ID, node_id, session.user_id),
            )
            if not legacy:
                engine.conn.execute(
                    "INSERT OR IGNORE INTO account_peer_keys (node_id,user_id,secret) VALUES (?, ?, ?)",
                    (node_id, session.user_id, secrets.token_urlsafe(48)),
                )
            engine.conn.execute(
                "UPDATE peer_login_requests SET approved_user=? WHERE code=?", (session.user_id, code),
            )
            log_audit(engine.conn, session.user_id, "peer.account.approve", detail=node_id)
    return RedirectResponse(f"/admin/peers/authorize?code={code}", status_code=303, headers=_NO_STORE)


@router.post("/api/peers/login/poll")
async def poll_peer_login(request: Request, data: PeerLoginPoll):
    engine = _configured(request)
    with engine._lock:
        row = engine.conn.execute(
            "SELECT node_id, approved_user FROM peer_login_requests"
            " WHERE poll_hash=? AND expires_at>? AND purpose='enrollment'",
            (_poll_hash(data.poll_token), int(time.time())),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Peer authorization expired")
        node_id, user_id = row
        if not user_id:
            return JSONResponse({"status": "pending"}, status_code=202, headers=_NO_STORE)
        enabled = engine.conn.execute(
            "SELECT 1 FROM users WHERE id=? AND disabled_at IS NULL", (user_id,),
        ).fetchone()
        if not enabled or user_for_node(engine.conn, instance_id=DEFAULT_INSTANCE_ID, node_id=node_id) != user_id:
            raise HTTPException(status_code=403, detail="Peer authorization revoked")
        key = peer_secret_for_instance(get_config(), DEFAULT_INSTANCE_ID, node_id)
        if not key:
            key = managed_peer_key(engine, node_id)
        if not key:
            raise HTTPException(status_code=403, detail="Peer authorization revoked")
    return JSONResponse({"node_id": node_id, "peer_key": key}, headers=_NO_STORE)


def bootstrap_approval(request: Request, node_id: str) -> bool:
    token = request.headers.get("x-animus-bootstrap-token", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise HTTPException(status_code=403, detail="Datano installer approval required")
    engine = _configured(request)
    with engine._lock:
        row = engine.conn.execute(
            "SELECT r.approved_user, u.auth_provider, u.disabled_at"
            " FROM peer_login_requests r LEFT JOIN users u ON u.id=r.approved_user"
            " WHERE r.poll_hash=? AND r.node_id=? AND r.purpose='bootstrap' AND r.expires_at>?",
            (_poll_hash(token), node_id, int(time.time())),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=403, detail="Datano installer approval expired or invalid")
        if row[0] is None:
            return False
        owner = user_for_node(engine.conn, instance_id=DEFAULT_INSTANCE_ID, node_id=node_id)
        if row[1] != AUTH_ENTRA_OIDC or row[2] or row[0] != (owner or DEFAULT_USER_ID):
            raise HTTPException(status_code=403, detail="Datano installer approval revoked")
    return True


@router.delete("/admin/api/entra/peer-keys/{node_id}")
async def revoke_account_peer(request: Request, node_id: str):
    session = get_current_admin(request)
    if session is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    engine = _require_owner(request, session)
    with engine._lock, engine.conn:
        removed = engine.conn.execute("DELETE FROM account_peer_keys WHERE node_id=?", (node_id,))
        if removed.rowcount != 1:
            raise HTTPException(status_code=404, detail="No account-issued key for this peer")
        engine.conn.execute("DELETE FROM peer_login_requests WHERE node_id=?", (node_id,))
        log_audit(engine.conn, session.user_id, "peer.account.revoke", detail=node_id)
    return JSONResponse({"revoked": True}, headers=_NO_STORE)
