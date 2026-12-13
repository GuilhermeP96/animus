"""FastAPI server — the central Animus Hub."""

from __future__ import annotations

import hashlib
import asyncio
import json
import logging
import os
import re
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel

from ..collector.models import CONNECTOR_SOURCE_PREFIX
from ..config import AnimusConfig
from ..indexer.engine import IndexEngine, StatsUnavailable
from ..multitenant import (
    AREA_PRIVATE, DEFAULT_INSTANCE_ID, ROLE_EDITOR, AccessDenied, AccessScope,
    adopt_legacy_memories, create_area, require_role, scope_for_node, workspace_for_name,
)
from ..network.crypto import verify_auth_header
from ..network.sync import SyncProtocol
from .instances import (
    InstanceEngines, peer_secret_for_instance, resolve_instance_id,
    valid_instance_id,
)
from .licensing import require_peer_license
from .peer_keys import insecure_local_test

logger = logging.getLogger("animus.server")

# ── Globals ──
_config: AnimusConfig | None = None
_engine: IndexEngine | None = None
_instance_engines: InstanceEngines | None = None
_connected_peers: dict[str, dict] = {}  # node_id -> presence info
_instance_peers: dict[str, dict[str, dict]] = {}

# A peer counts as "online" when seen (WS message or HTTP sync) within this
# window. 3× the default 300s collect interval, so one missed cycle doesn't
# flap the Brotherhood page.
_PEER_ONLINE_TTL_SECONDS = 900


def _note_peer_activity(
    node_id: str,
    node_name: str = "",
    transport: str = "http",
    *,
    node_version: str = "",
    hostname: str = "",
    os_name: str = "",
    os_version: str = "",
    instance_id: str = DEFAULT_INSTANCE_ID,
    user_id: str = "",
) -> dict:
    """Upsert a presence entry for a peer.

    Most peers sync over plain HTTP (``/api/sync/push|pull``) and never open
    the WebSocket — without this, ``_connected_peers`` only ever reflected WS
    clients and the Brotherhood page stayed empty.
    """
    if not node_id:
        return {}
    now = datetime.now(timezone.utc).isoformat()
    peers = _connected_peers if instance_id == DEFAULT_INSTANCE_ID else _instance_peers.setdefault(instance_id, {})
    info = peers.get(node_id)
    if info is None:
        info = {
            "node_id": node_id,
            "node_name": node_name,
            "capabilities": [],
            "connected_at": now,
        }
        peers[node_id] = info
    if node_name:
        info["node_name"] = node_name
    for key, value in (
        ("node_version", node_version),
        ("hostname", hostname),
        ("os_name", os_name),
        ("os_version", os_version),
    ):
        if value:
            info[key] = value
    info["last_seen"] = now
    info["transport"] = transport
    info["user_id"] = user_id
    return info


def _peer_is_online(info: dict) -> bool:
    last = info.get("last_seen") or info.get("connected_at")
    if not last:
        return False
    try:
        dt = datetime.fromisoformat(last)
    except (ValueError, TypeError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() < _PEER_ONLINE_TTL_SECONDS


def _peers_with_status(instance_id: str = DEFAULT_INSTANCE_ID, user_id: str | None = None) -> list[dict]:
    peers = _connected_peers if instance_id == DEFAULT_INSTANCE_ID else _instance_peers.get(instance_id, {})
    return [
        {
            **info,
            "display_name": info.get("node_name") or info.get("hostname") or info["node_id"],
            "online": _peer_is_online(info),
        }
        for info in peers.values()
        if user_id is None or info.get("user_id") in {"", user_id}
    ]

# ── Rate limiter (in-memory) ──
_RATE_LIMIT_REQUESTS = 60  # max requests
_RATE_LIMIT_WINDOW = 60    # per window (seconds)
_rate_buckets: dict[str, list[float]] = defaultdict(list)


def get_config() -> AnimusConfig:
    assert _config is not None
    return _config


def get_engine(instance_id: str | None = None) -> IndexEngine:
    """Engine for one instance. ``None``/``"default"`` returns the legacy
    global engine (the default instance's database)."""
    if instance_id is None or instance_id == DEFAULT_INSTANCE_ID:
        assert _engine is not None
        return _engine
    assert _instance_engines is not None
    return _instance_engines.get(instance_id)


def get_instance_id(request: Request) -> str:
    """Instance resolved by the prefix middleware (``/i/<id>/...``),
    else by the ``X-Animus-Instance`` header, else ``default``."""
    state_id = getattr(request.state, "instance_id", None)
    if state_id:
        return state_id
    instance_id, _ = resolve_instance_id(request.url.path, dict(request.headers))
    return instance_id


def _migrate_unwrap_transcript_envelopes(engine: IndexEngine) -> None:
    """Repair transcript memories collected before v0.4.8.

    The pre-0.4.8 Copilot collector probed ``data.get("content")`` at the
    top level of each JSONL line, but VS Code's transcript format wraps
    the message inside ``{"type": ..., "data": {"content": ...}}``. The
    probe missed every record and fell back to writing the *raw* JSON
    line into the memory body — which is what produced the unreadable
    backslash-soup in the admin UI.

    This migration walks any row whose ``content`` looks like a JSON
    envelope (starts with ``{"type"``) and replaces it with the unwrapped
    message text, when present.
    """
    with engine._lock:
        rows = engine.conn.execute(
            "SELECT id, content FROM memories "
            "WHERE type = 'copilot_chat' AND content LIKE '{\"type\"%' "
            "LIMIT 200000"
        ).fetchall()
        repaired = 0
        truncated_recovered = 0
        # Regex used to recover `"content": "<value>"` from truncated rows
        # where json.loads fails. It only matches the *first* content key,
        # which on assistant/user message envelopes is the human-readable
        # body — exactly what the UI should render.
        content_re = re.compile(r'"content"\s*:\s*"((?:[^"\\]|\\.)*)"', re.DOTALL)
        for row in rows:
            mem_id = row["id"]
            raw = row["content"] or ""
            text: str | None = None
            try:
                data = json.loads(raw)
            except (TypeError, ValueError):
                # Truncated JSON (the pre-0.4.9 collector capped lines at 50KB).
                # Best-effort recover the first `content` field via regex.
                match = content_re.search(raw)
                if match:
                    try:
                        text = json.loads('"' + match.group(1) + '"')
                        truncated_recovered += 1
                    except ValueError:
                        text = None
                if not text:
                    # Even more aggressive: the closing quote was cut off.
                    # Grab everything after the first `"content":"`, drop a
                    # trailing partial escape, and decode.
                    open_re = re.search(r'"content"\s*:\s*"', raw)
                    if open_re:
                        tail = raw[open_re.end():]
                        # Strip a dangling backslash that would break decoding.
                        if tail.endswith("\\"):
                            tail = tail[:-1]
                        try:
                            text = json.loads('"' + tail + '"')
                            truncated_recovered += 1
                        except ValueError:
                            # Last resort: manual unescape, accept some loss.
                            text = (
                                tail.replace("\\r\\n", "\n")
                                .replace("\\n", "\n")
                                .replace("\\t", "\t")
                                .replace('\\"', '"')
                                .replace("\\\\", "\\")
                            )
                            truncated_recovered += 1
                if not text:
                    continue
            else:
                payload = data.get("data") if isinstance(data.get("data"), dict) else data
                text = (
                    payload.get("content")
                    or payload.get("text")
                    or payload.get("message")
                    or data.get("content")
                    or data.get("text")
                    or data.get("message")
                    or ""
                )
                if isinstance(text, list):
                    text = "\n".join(
                        p.get("text", "") if isinstance(p, dict) else str(p) for p in text
                    ).strip()
            if not isinstance(text, str) or not text.strip():
                continue
            engine.conn.execute(
                "UPDATE memories SET content = ? WHERE id = ?",
                (text, mem_id),
            )
            repaired += 1
        engine.conn.commit()
    if repaired:
        logger.info(
            "Hub migration: unwrapped %d transcript-envelope memories "
            "(%d via truncated-JSON recovery)",
            repaired, truncated_recovered,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _config, _engine, _instance_engines
    _config = AnimusConfig.load()
    _config.node_role = "hub"
    _config.ensure_dirs()
    # The hub aggregates the entire mesh, including cold index reads after a
    # restart. Peers retain the smaller local budget.
    _engine = IndexEngine(_config.db_path, stats_query_timeout=8.0)
    _instance_engines = InstanceEngines(_config)
    # Multi-user adoption: pre-multiuser rows become real workspaces of
    # the default private area, so legacy peers keep seeing their data.
    try:
        adopt_legacy_memories(_engine.conn)
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("Hub legacy-workspace adoption failed: %s", exc)
    # Hub-side migration: any memory already in the DB is, by definition,
    # synced (the hub is the destination). Without this backfill the admin
    # UI shows every imported memory as "Pending" forever.
    try:
        with _engine._lock:
            updated = _engine.conn.execute(
                "UPDATE memories SET synced = 1 WHERE synced = 0"
            ).rowcount
            _engine.conn.commit()
        if updated:
            logger.info("Hub migration: marked %d backlog memories as synced", updated)
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("Hub synced-flag backfill failed: %s", exc)
    # Hub-side migration: repair Copilot transcript memories that were
    # collected before v0.4.8, where the collector stored the raw JSONL
    # line (heavily escaped) instead of the actual message body.
    # This historical repair reads payloads and may rewrite them. Run it only
    # during an explicitly scheduled maintenance startup for a legacy import.
    if os.environ.get("ANIMUS_REPAIR_LEGACY_TRANSCRIPTS") == "1":
        _migrate_unwrap_transcript_envelopes(_engine)
    logger.info("Animus Hub started — node=%s", _config.node_id)
    yield
    if _engine:
        _engine.close()
    if _instance_engines:
        _instance_engines.close_all()
    logger.info("Animus Hub stopped")


app = FastAPI(
    title="Animus Hub",
    description="Central memory synchronization server — Animus Hub",
    version="0.1.0",
    lifespan=lifespan,
)

def _get_cors_origins() -> list[str]:
    import os
    origins = os.environ.get("ANIMUS_CORS_ORIGINS", "")
    if origins:
        return [o.strip() for o in origins.split(",") if o.strip()]
    return ["*"]


app.add_middleware(
    CORSMiddleware,
    allow_origins=_get_cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Admin Panel ──
from .admin_routes import router as admin_router  # noqa: E402

app.include_router(admin_router)
from .connector_api import router as connector_router  # noqa: E402
app.include_router(connector_router)
from .dot_mcp import router as dot_mcp_router  # noqa: E402
app.include_router(dot_mcp_router)
from .peer_enrollment import router as enrollment_router, managed_peer_key  # noqa: E402
app.include_router(enrollment_router)


@app.middleware("http")
async def instance_middleware(request: Request, call_next):
    """Resolve the instance from ``/i/<instance_id>/...`` (prefix is
    stripped before routing) or the ``X-Animus-Instance`` header."""
    instance_id, stripped = resolve_instance_id(
        request.scope.get("path", ""), dict(request.headers))
    request.scope["path"] = stripped
    request.scope["raw_path"] = stripped.encode()
    request.state.instance_id = instance_id
    return await call_next(request)


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    """Simple sliding-window rate limiter per client IP (and instance)."""
    client_ip = request.client.host if request.client else "unknown"
    instance_id = getattr(request.state, "instance_id", DEFAULT_INSTANCE_ID)
    bucket_key = f"{client_ip}|{instance_id}"
    now = time.monotonic()
    bucket = _rate_buckets[bucket_key]
    # Prune expired entries
    cutoff = now - _RATE_LIMIT_WINDOW
    _rate_buckets[bucket_key] = bucket = [t for t in bucket if t > cutoff]
    if len(bucket) >= _RATE_LIMIT_REQUESTS:
        return JSONResponse(status_code=429, content={"detail": "Too many requests"})
    bucket.append(now)
    return await call_next(request)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    from .security_headers import SECURITY_HEADERS

    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    return response


# ── Auth Dependency ──

def _resolve_peer_secret(config, instance_id: str, node_id: str) -> str:
    secret = peer_secret_for_instance(config, instance_id, node_id)
    if secret or not node_id or instance_id != DEFAULT_INSTANCE_ID or not config.entra_owner_object_id:
        return secret
    return managed_peer_key(get_engine(), node_id)


async def verify_peer(request: Request) -> str:
    """Verify peer authentication. Returns node_id.

    Resolves the instance (prefix/header/default) and verifies the HMAC
    against that instance's secret/registry. Attaches the caller's
    access scope (``request.state.scope``) for the endpoints.
    """
    config = get_config()
    instance_id = get_instance_id(request)
    if insecure_local_test(config):
        node_id = request.headers.get("x-animus-node", "anonymous")
        request.state.instance_id = instance_id
        request.state.user_id = "default-user"
        request.state.scope = AccessScope(allowed_workspace_ids=None)
        return node_id
    try:
        secret = _resolve_peer_secret(
            config, instance_id, request.headers.get('x-animus-node', ''))
    except (OSError, ValueError, TypeError):
        raise HTTPException(status_code=503, detail='Peer credential registry unavailable') from None
    if not secret:
        raise HTTPException(status_code=401, detail='Peer authentication unavailable')

    # Read body up front so we can include its hash in the signed
    # payload. FastAPI caches the result on the Request object, so
    # the downstream pydantic dependency still sees the same bytes.
    body = await request.body() if request.method in ("POST", "PUT", "PATCH") else b""

    if not verify_auth_header(secret, dict(request.headers), body=body):
        raise HTTPException(status_code=401, detail="Invalid authentication")
    node_id = request.headers["x-animus-node"]
    metadata: dict[str, Any] = {}
    if body:
        try:
            metadata = json.loads(body)
            if not isinstance(metadata, dict):
                raise HTTPException(status_code=400, detail='Peer request must be a JSON object')
        except (TypeError, ValueError):
            metadata = {}
    if metadata.get("node_id") and metadata["node_id"] != node_id:
        raise HTTPException(status_code=403, detail="Authenticated node does not match request body")
    engine = get_engine(instance_id)
    try:
        scope = scope_for_node(engine.conn, node_id, instance_id)
    except AccessDenied:
        raise HTTPException(status_code=403, detail="Peer account is unavailable") from None
    request.state.instance_id = instance_id
    request.state.user_id = scope.user_id
    request.state.scope = scope
    await require_peer_license(
        node_id,
        node_name=str(metadata.get("node_name") or ""),
        hostname=str(metadata.get("hostname") or ""),
        client_version=str(metadata.get("node_version") or metadata.get("version") or ""),
        tenant_id=DEFAULT_INSTANCE_ID if instance_id == DEFAULT_INSTANCE_ID else instance_id,
        user_id=scope.user_id,
    )
    return node_id


def _request_scope(request: Request, engine: IndexEngine) -> AccessScope:
    """Access scope attached by :func:`verify_peer` (hub), or the legacy
    unscoped scope for direct/local calls."""
    scope = getattr(request.state, "scope", None)
    if isinstance(scope, AccessScope):
        if not scope.legacy_node_id:
            return scope
        with engine._lock:
            try:
                return scope_for_node(engine.conn, scope.legacy_node_id, scope.instance_id)
            except AccessDenied:
                raise HTTPException(403, detail="Peer account is unavailable") from None
    return AccessScope(allowed_workspace_ids=[])


def _ingest_peer_memories(engine, scope, node_id, memories, workspace_id=None):
    """Resolve the writable workspace before copying peer data into the Hub."""
    if node_id.startswith(CONNECTOR_SOURCE_PREFIX) or any(memory.source_node != node_id for memory in memories):
        raise AccessDenied("A peer may only upload its own memories")
    with engine._lock:
        if scope.legacy_node_id:
            scope = scope_for_node(engine.conn, node_id, scope.instance_id)
        if scope.denied_workspace_ids:
            if workspace_id in scope.denied_workspace_ids:
                raise AccessDenied("This peer cannot write to that workspace")
            if not workspace_id:
                denied_names = {
                    row[0] for row in engine.conn.execute(
                        """SELECT w.name, w.id FROM workspaces w JOIN areas a ON a.id = w.area_id
                           WHERE a.id = (SELECT id FROM areas WHERE kind = ? AND instance_id = ?
                                         AND owner_user_id = ? ORDER BY created_at, id LIMIT 1)""",
                        (AREA_PRIVATE, scope.instance_id, scope.user_id),
                    ) if row[1] in scope.denied_workspace_ids
                }
                if any(((memory.workspace or "").strip() or "default") in denied_names for memory in memories):
                    raise AccessDenied("This peer cannot write to that workspace")
        if workspace_id:
            workspace = engine.conn.execute(
                "SELECT a.id, a.tenant_id FROM workspaces w JOIN areas a ON a.id = w.area_id"
                " WHERE w.id = ? AND a.instance_id = ?",
                (workspace_id, scope.instance_id),
            ).fetchone()
            if not workspace:
                raise AccessDenied("This workspace is unavailable")
            require_role(engine.conn, workspace_id, scope.user_id, ROLE_EDITOR)
            area_id, tenant_id = workspace
        else:
            if not memories:
                return 0
            area = engine.conn.execute(
                "SELECT id, tenant_id FROM areas WHERE kind = ? AND instance_id = ?"
                " AND owner_user_id = ? ORDER BY created_at, id LIMIT 1",
                (AREA_PRIVATE, scope.instance_id, scope.user_id),
            ).fetchone()
            if area:
                area_id, tenant_id = area
            else:
                tenant_id = "default"
                area_id = create_area(
                    engine.conn, instance_id=scope.instance_id, tenant_id=tenant_id,
                    kind=AREA_PRIVATE, owner_user_id=scope.user_id,
                )
        by_workspace = {}
        for memory in memories:
            by_workspace.setdefault(memory.workspace or "", []).append(memory)
        count = 0
        for name, group in by_workspace.items():
            target = workspace_id or workspace_for_name(
                engine.conn, area_id=area_id, name=name, owner_user_id=scope.user_id,
            )
            count += engine.index_batch(group, synced=True, scope={
                "tenant_id": tenant_id, "instance_id": scope.instance_id,
                "area_id": area_id, "workspace_id": target, "owner_user_id": scope.user_id,
            })
        return count


# ── Request/Response Models ──

class PushRequest(BaseModel):
    type: str = "PUSH"
    node_id: str
    node_name: str = ""
    node_version: str = ""
    hostname: str = ""
    os_name: str = ""
    os_version: str = ""
    count: int = 0
    memories: list[dict[str, Any]]
    timestamp: str = ""
    instance_id: str = "default"
    workspace_id: str | None = None


class PullRequest(BaseModel):
    node_id: str
    node_name: str = ""
    node_version: str = ""
    hostname: str = ""
    os_name: str = ""
    os_version: str = ""
    since: str | None = None
    limit: int = 100
    include_self: bool = False  # If True, also return memories from the requesting node
    instance_id: str = "default"
    workspace_id: str | None = None


class SearchRequest(BaseModel):
    query: str
    node_id: str = ""
    mem_type: str | None = None
    workspace: str | None = None
    limit: int = 20
    instance_id: str = "default"
    workspace_id: str | None = None


# ── API Routes ──

@app.get("/")
async def root():
    from .. import __version__
    return {
        "name": "Animus Hub",
        "version": __version__,
        "status": "operational",
        "codename": "Animus Hub",
    }


@app.get("/api/version")
async def api_version():
    """Latest version peers should auto-update to.

    Unauthenticated on purpose — the only thing it discloses is the version
    string the hub is already serving from ``/`` and ``/docs``. Peers poll
    this endpoint periodically; see :mod:`animus.network.updater`.

    The pin can be overridden by env so the hub op can park peers on an
    older release (``ANIMUS_PIN_VERSION=0.4.15``) or stage a roll-out
    (``ANIMUS_PIN_GIT_REF=v0.5.0-rc.1``) without rebuilding the image.
    """
    from .. import __version__

    latest = os.environ.get("ANIMUS_PIN_VERSION", __version__)
    return {
        "latest": latest,
        "min_compat": os.environ.get("ANIMUS_MIN_COMPAT", ""),
        "channel": os.environ.get("ANIMUS_CHANNEL", "stable"),
        "install_url": os.environ.get(
            "ANIMUS_INSTALL_URL",
            "git+https://github.com/GuilhermeP96/animus.git",
        ),
        "git_ref": os.environ.get("ANIMUS_GIT_REF", "licensing-managment"),
        "package_url": "/api/peers/package.whl" if latest == __version__ or _baked_package(latest) else "",
        "notes": os.environ.get("ANIMUS_RELEASE_NOTES", ""),
    }


@app.get("/health/live")
def liveness():
    """Cheap process health; detailed index counts live at /health."""
    get_engine()
    return {"status": "alive"}


@app.get("/health")
def health():
    engine = get_engine()
    try:
        engine.check_health()
    except Exception:
        return JSONResponse(status_code=503, content={'status': 'unhealthy', 'database': 'unavailable'})
    stats = engine.cached_stats()
    return {
        "status": "healthy",
        "database": "available",
        "memories": stats["total_memories"] if stats else None,
        "nodes": stats["unique_nodes"] if stats else None,
        "stats_age_seconds": stats["stats_age_seconds"] if stats else None,
        "stats_status": stats["stats_status"] if stats else "unavailable",
        "stats_degraded": stats["stats_degraded"] if stats else True,
        "peers_online": sum(1 for p in _connected_peers.values() if _peer_is_online(p)),
    }


@app.get("/api/stats")
async def stats(request: Request, node_id: str = Depends(verify_peer)):
    engine = get_engine(get_instance_id(request))
    try:
        return await run_in_threadpool(engine.get_stats)
    except StatsUnavailable as exc:
        return JSONResponse(status_code=503, content=exc.payload(), headers={"Retry-After": "30"})


@app.post("/api/sync/push")
async def sync_push(request: Request, req: PushRequest, node_id: str = Depends(verify_peer)):
    """Receive memories from a peer."""
    instance_id = get_instance_id(request)
    engine = get_engine(instance_id)
    scope = _request_scope(request, engine)
    _note_peer_activity(
        req.node_id, req.node_name, transport="http",
        node_version=req.node_version, hostname=req.hostname,
        os_name=req.os_name, os_version=req.os_version,
        instance_id=instance_id, user_id=scope.user_id,
    )
    data = req.model_dump()
    memories, skipped = SyncProtocol.memories_from_push(data)
    try:
        new_count = _ingest_peer_memories(engine, scope, node_id, memories, req.workspace_id)
    except AccessDenied:
        raise HTTPException(status_code=403, detail="Peer cannot write these memories") from None

    logger.info(
        "PUSH from %s (%s): %d memories, %d new, %d skipped",
        req.node_id, req.node_name, len(memories), new_count, skipped,
    )

    return {
        "status": "ok",
        "received": len(memories),
        "new": new_count,
        "skipped": skipped,
        "total": (engine.cached_stats() or {}).get('total_memories'),
    }


@app.post("/api/sync/pull")
async def sync_pull(request: Request, req: PullRequest, node_id: str = Depends(verify_peer)):
    """Send memories to a peer.

    By default returns memories from OTHER nodes only. Set ``include_self=True``
    to also receive memories the peer originally pushed (useful when the peer's
    local DB was lost / rebuilt and needs to re-hydrate from the hub).

    Results are restricted to the workspaces the caller may read.
    """
    instance_id = get_instance_id(request)
    engine = get_engine(instance_id)
    scope = _request_scope(request, engine)
    _note_peer_activity(
        req.node_id, req.node_name, transport="http",
        node_version=req.node_version, hostname=req.hostname,
        os_name=req.os_name, os_version=req.os_version,
        instance_id=instance_id, user_id=scope.user_id,
    )

    conditions: list[str] = []
    params: list[Any] = []

    if not req.include_self:
        conditions.append("source_node != ?")
        params.append(req.node_id)
    if req.since:
        conditions.append("timestamp > ?")
        params.append(req.since)
    if scope.allowed_workspace_ids is not None:
        if not scope.allowed_workspace_ids:
            return {"type": "PULL_RESPONSE", "count": 0, "memories": []}
        placeholders = ",".join("?" for _ in scope.allowed_workspace_ids)
        conditions.append(f"workspace_id IN ({placeholders})")
        params.extend(scope.allowed_workspace_ids)
    if req.workspace_id:
        conditions.append("workspace_id = ?")
        params.append(req.workspace_id)

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    params.append(req.limit)
    query = f"SELECT * FROM memories {where} ORDER BY timestamp DESC LIMIT ?"

    rows = engine.conn.execute(query, params).fetchall()
    memories_data = [dict(r) for r in rows]

    return {
        "type": "PULL_RESPONSE",
        "count": len(memories_data),
        "memories": memories_data,
    }


@app.post("/api/search")
async def search_memories(request: Request, req: SearchRequest, node_id: str = Depends(verify_peer)):
    """Search across all indexed memories — Eagle Vision.

    Results are restricted to the workspaces the caller may read.
    """
    instance_id = get_instance_id(request)
    engine = get_engine(instance_id)
    scope = _request_scope(request, engine)
    results = engine.search(
        req.query,
        mem_type=req.mem_type,
        workspace=req.workspace,
        workspace_id=req.workspace_id,
        limit=req.limit,
        allowed_workspace_ids=scope.allowed_workspace_ids,
    )
    return {
        "query": req.query,
        "count": len(results),
        "results": results,
    }


@app.get("/api/memories/recent")
async def recent_memories(request: Request, limit: int = 20, node_id: str = Depends(verify_peer)):
    instance_id = get_instance_id(request)
    engine = get_engine(instance_id)
    scope = _request_scope(request, engine)
    return {"memories": engine.get_recent(
        limit, allowed_workspace_ids=scope.allowed_workspace_ids)}


@app.get("/api/peers")
async def list_peers(request: Request, node_id: str = Depends(verify_peer)):
    return {"peers": _peers_with_status(get_instance_id(request), request.state.user_id)}


@app.get("/api/peers/update-kit.zip", name="peer_update_kit")
async def peer_update_kit(
    request: Request,
    authenticated_node_id: str = Depends(verify_peer),
):
    """Let an authenticated peer download its own install/update/repair kit."""
    if get_instance_id(request) != DEFAULT_INSTANCE_ID:
        raise HTTPException(status_code=404, detail="Installer kit is unavailable for this instance")
    from .admin_routes import _installer_response, _require_peer_id, _safe_peer_value

    nid = _require_peer_id(authenticated_node_id)
    known = _connected_peers.get(authenticated_node_id, {})
    raw_name = known.get("node_name") or known.get("hostname")
    nname = _safe_peer_value(raw_name, f"peer-{nid}")
    secret = _resolve_peer_secret(get_config(), DEFAULT_INSTANCE_ID, nid)
    if not secret:
        raise HTTPException(status_code=401, detail="Peer authentication unavailable")
    return _installer_response(
        request, nid, nname, str(known.get("os_name") or ""), peer_key=secret
    )


@app.get("/api/peers/bootstrap/{filename}", include_in_schema=False)
def peer_bootstrap_launcher(filename: str):
    from .admin_routes import _INSTALLER_KIT_DIR

    if filename not in {"install.sh", "install.ps1", "bootstrap.py"}:
        raise HTTPException(status_code=404, detail="Unknown installer launcher")
    return FileResponse(_INSTALLER_KIT_DIR / filename, media_type="text/plain",
                        headers={"Cache-Control": "no-store"})


def _bootstrap_needs_sso() -> bool:
    config = get_config()
    return bool(config.entra_tenant_id or config.entra_owner_object_id)


@app.post("/api/peers/bootstrap-authorize", include_in_schema=False)
async def peer_bootstrap_authorize(request: Request, node_id: str = Depends(verify_peer)):
    from .admin_routes import _require_peer_id
    from .peer_enrollment import start_peer_approval

    if not _bootstrap_needs_sso():
        return JSONResponse({"required": False}, headers={"Cache-Control": "no-store"})
    return start_peer_approval(request, _require_peer_id(node_id), purpose="bootstrap")


@app.get("/api/peers/bootstrap-approval", include_in_schema=False)
async def peer_bootstrap_approval(request: Request, node_id: str = Depends(verify_peer)):
    from .peer_enrollment import bootstrap_approval

    approved = bootstrap_approval(request, node_id)
    return JSONResponse(
        {"approved": approved}, status_code=200 if approved else 202,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/peers/bootstrap-bundles/{target}.zip", include_in_schema=False)
@app.head("/api/peers/bootstrap-bundles/{target}.zip", include_in_schema=False)
def peer_bootstrap_bundle(request: Request, target: str, node_id: str = Depends(verify_peer)):
    from .peer_enrollment import bootstrap_approval

    if _bootstrap_needs_sso() and not bootstrap_approval(request, node_id):
        raise HTTPException(status_code=403, detail="Datano installer approval pending")
    if not re.fullmatch(r"(windows|macos|linux|alpine)-(x86_64|aarch64)-cp31[1-4]", target):
        raise HTTPException(status_code=404, detail="Unknown peer platform")
    root = Path(os.environ.get("ANIMUS_BOOTSTRAP_DIR", "/opt/animus-bootstrap"))
    archive = root / f"{target}.zip"
    try:
        digest = archive.with_suffix(".sha256").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        digest = ""
    if not archive.is_file() or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise HTTPException(status_code=503, detail="Hub installer bundle unavailable for this platform")
    return FileResponse(
        archive, filename=f"animus-{target}.zip", media_type="application/zip",
        headers={"Cache-Control": "private, no-store", "X-Animus-Package-SHA256": digest},
    )


@app.get("/api/peers/package.whl", name="peer_update_package")
async def peer_update_package(
    authenticated_node_id: str = Depends(verify_peer),
):
    """Serve the exact wheel baked into this Hub image to an authenticated peer."""
    from .. import __version__

    version = os.environ.get("ANIMUS_PIN_VERSION", __version__)
    package = _baked_package(version)
    if not package:
        raise HTTPException(
            status_code=503,
            detail=f"Hub package for Animus {version} is not available",
        )
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    return FileResponse(
        package,
        media_type="application/octet-stream",
        filename=package.name,
        headers={
            "Cache-Control": "private, no-store",
            "X-Animus-Version": version,
            "X-Animus-Package-Filename": package.name,
            "X-Animus-Package-SHA256": digest,
        },
    )


def _baked_package(version: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9_.+\-]{1,80}", version):
        return None
    package_dir = Path(os.environ.get("ANIMUS_PACKAGE_DIR", "/opt/animus-packages"))
    normalized = version.replace("-", "_")
    candidates = sorted(package_dir.glob(f"animus-{normalized}-*.whl"))
    return candidates[-1] if candidates else None


# ── WebSocket for realtime sync ──


def _ws_origin_allowed(origin: str) -> bool:
    """Allowlist of Origins permitted to open the sync WebSocket.

    Set ``ANIMUS_WS_ALLOWED_ORIGINS`` to a comma-separated list. If
    empty, only requests with no Origin header (i.e. native peer
    clients, not browsers) are accepted. ``*`` disables the check
    (dev only).
    """
    import os
    allow = os.environ.get("ANIMUS_WS_ALLOWED_ORIGINS", "").strip()
    if allow == "*":
        return True
    if not origin:
        # Non-browser clients (httpx, websockets lib) typically don't
        # send Origin; that's fine. CSRF only applies to browsers.
        return True
    allowed = {o.strip() for o in allow.split(",") if o.strip()}
    return origin in allowed


@app.websocket("/ws/sync")
async def websocket_sync(ws: WebSocket):
    """WebSocket endpoint for realtime peer synchronization."""
    origin = ws.headers.get("origin", "")
    if not _ws_origin_allowed(origin):
        await ws.close(code=4403, reason="Origin not allowed")
        return

    await ws.accept()
    peer_node_id = None
    presence = None

    try:
        # Wait for handshake
        raw = await asyncio.wait_for(ws.receive_text(), timeout=10)
        if len(raw) > 8192:
            await ws.close(code=1009, reason='Handshake too large')
            return
        msg = SyncProtocol.parse(raw)

        if msg["type"] != "HANDSHAKE":
            await ws.close(code=4001, reason="Expected HANDSHAKE")
            return

        peer_node_id = msg["node_id"]
        config = get_config()
        instance_id = resolve_instance_id(ws.scope.get("path", ""), dict(ws.headers))[0]
        if not valid_instance_id(instance_id):
            await ws.close(code=4003, reason="Invalid instance")
            return

        # Verify auth if configured. The handshake message itself is
        # the signed body, so a stolen header alone can't be replayed
        # against a different handshake.
        try:
            secret = _resolve_peer_secret(config, instance_id, peer_node_id)
        except (OSError, ValueError, TypeError):
            await ws.close(code=1013, reason='Peer credential registry unavailable')
            return
        if not secret and not insecure_local_test(config):
            await ws.close(code=4003, reason='Peer authentication unavailable')
            return
        if secret:
            sig_headers = {
                "x-animus-node": msg.get("node_id", ""),
                "x-animus-timestamp": str(msg.get("timestamp", "")),
                "x-animus-nonce": msg.get("nonce", ""),
                "x-animus-signature": msg.get("signature", ""),
            }
            signed_body = (
                f"{msg.get('node_id', '')}|{msg.get('node_name', '')}|"
                f"{msg.get('timestamp', '')}|{msg.get('nonce', '')}"
            )
            if not verify_auth_header(
                secret, sig_headers, body=signed_body
            ):
                await ws.close(code=4003, reason="Invalid auth signature")
                return

        try:
            engine = get_engine(instance_id)
            scope = scope_for_node(engine.conn, peer_node_id, instance_id)
            await require_peer_license(
                peer_node_id,
                node_name=str(msg.get("node_name") or ""),
                hostname=str(msg.get("hostname") or ""),
                client_version=str(msg.get("version") or ""),
                tenant_id=instance_id,
                user_id=scope.user_id,
            )
        except AccessDenied:
            await ws.close(code=4403, reason="Peer account is unavailable")
            return
        except HTTPException as exc:
            await ws.close(code=4403 if exc.status_code == 403 else 1013, reason=str(exc.detail))
            return

        presence = _note_peer_activity(
            peer_node_id, msg.get("node_name", ""), transport="ws",
            node_version=msg.get("version", ""), hostname=msg.get("hostname", ""),
            os_name=msg.get("os_name", ""), os_version=msg.get("os_version", ""),
            instance_id=instance_id, user_id=scope.user_id,
        )
        presence["capabilities"] = msg.get("capabilities", [])
        logger.info("Peer connected: %s (%s)", peer_node_id, msg.get("node_name"))

        await ws.send_text(SyncProtocol.ack("HANDSHAKE", 1))

        # Message loop
        while True:
            raw = await ws.receive_text()
            if secret and _resolve_peer_secret(config, instance_id, peer_node_id) != secret:
                await ws.close(code=4003, reason='Peer credential changed')
                return
            msg = SyncProtocol.parse(raw)
            try:
                scope = scope_for_node(engine.conn, peer_node_id, instance_id)
            except AccessDenied:
                await ws.close(code=4403, reason="Peer account is unavailable")
                return

            if msg["type"] == "PUSH":
                memories, _skipped = SyncProtocol.memories_from_push(msg)
                try:
                    new_count = _ingest_peer_memories(
                        engine, scope, peer_node_id, memories, msg.get("workspace_id"),
                    )
                except AccessDenied:
                    await ws.close(code=4403, reason="Peer cannot write these memories")
                    return
                await ws.send_text(SyncProtocol.ack("PUSH", new_count, [m.id for m in memories]))

            elif msg["type"] == "PULL":
                pull_conditions: list[str] = []
                pull_params: list = []
                if not msg.get("include_self", False):
                    pull_conditions.append("source_node != ?")
                    pull_params.append(peer_node_id)
                if scope.allowed_workspace_ids is not None:
                    if not scope.allowed_workspace_ids:
                        await ws.send_text(SyncProtocol.result([]))
                        continue
                    placeholders = ",".join("?" for _ in scope.allowed_workspace_ids)
                    pull_conditions.append(f"workspace_id IN ({placeholders})")
                    pull_params.extend(scope.allowed_workspace_ids)
                pull_where = f"WHERE {' AND '.join(pull_conditions)}" if pull_conditions else ""
                pull_params.append(msg.get("limit", 100))
                rows = engine.conn.execute(
                    f"SELECT * FROM memories {pull_where} ORDER BY timestamp DESC LIMIT ?",
                    pull_params,
                ).fetchall()
                await ws.send_text(SyncProtocol.result([dict(r) for r in rows]))

            elif msg["type"] == "QUERY":
                results = engine.search(
                    msg["query"],
                    allowed_workspace_ids=scope.allowed_workspace_ids,
                )
                await ws.send_text(SyncProtocol.result(results, msg["query"]))

            elif msg["type"] == "HEARTBEAT":
                presence["last_heartbeat"] = datetime.now(timezone.utc).isoformat()
                _note_peer_activity(
                    peer_node_id, transport="ws", instance_id=instance_id, user_id=scope.user_id,
                )

    except WebSocketDisconnect:
        logger.info("Peer disconnected: %s", peer_node_id)
    except Exception as e:
        logger.error("WebSocket error: %s", e)
    finally:
        # Keep the entry — presence now fades via the last_seen TTL, so a
        # peer that falls back to HTTP sync (or briefly drops the WS) still
        # shows up on the Brotherhood page with its last activity.
        if presence:
            presence["transport"] = "ws (closed)"


def create_app(config: AnimusConfig | None = None) -> FastAPI:
    """Create the FastAPI app (for programmatic use)."""
    global _config, _engine, _instance_engines
    if config:
        _config = config
        _config.ensure_dirs()
        _engine = IndexEngine(_config.db_path)
        _instance_engines = InstanceEngines(_config)
    return app
