"""Stateless Streamable HTTP MCP for the private ChatGPT connector."""

import json
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .app import get_config
from .connector_api import (
    READ_SCOPE, WRITE_SCOPE, ConnectorFetch, ConnectorSearch, ConnectorSync,
    _authorize_connector, _connector_settings, _fetch_for_subject, _search_for_subject,
    _sync_for_subject,
)

router = APIRouter()
_MCP_PATH = "/mcp/dot"
_METADATA_PATH = "/.well-known/oauth-protected-resource/mcp/dot"
_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
_ALLOWED_ORIGINS = {"https://chatgpt.com", "https://www.chatgpt.com"}
_NO_STORE = {"Cache-Control": "private, no-store"}
_TOOLS = {
    "search": (ConnectorSearch, _search_for_subject,
               "Find short matching excerpts in authorized Animus workspaces.", READ_SCOPE),
    "fetch": (ConnectorFetch, _fetch_for_subject,
              "Read original memory text by ID. Continue with next_offset when supplied.", READ_SCOPE),
}
_SYNC_TOOL = (ConnectorSync, _sync_for_subject,
              "Create or edit this connector's own memory in the assigned Animus workspace."
              " Reuse the external ID and the last saved revision for edits.", WRITE_SCOPE)


def _resource(request: Request) -> tuple[str, str, str]:
    tenant, audience, _, _ = _connector_settings(request, dot=True)
    url = urlsplit(get_config().entra_redirect_uri)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise HTTPException(status_code=404, detail="Connector unavailable")
    return f"https://{url.netloc}", tenant, f"api://{audience}"


@router.get("/.well-known/oauth-protected-resource")
@router.get(_METADATA_PATH)
async def oauth_resource_metadata(request: Request):
    base, tenant, audience = _resource(request)
    scopes = [READ_SCOPE]
    if get_config().connector_write_workspace_id:
        scopes.append(WRITE_SCOPE)
    return {
        "resource": base + _MCP_PATH,
        "authorization_servers": [f"https://login.microsoftonline.com/{tenant}/v2.0"],
        "scopes_supported": [f"{audience}/{scope}" for scope in scopes],
        "bearer_methods_supported": ["header"],
    }


def _rpc(id_, *, result=None, code=None, message=""):
    payload = {"jsonrpc": "2.0", "id": id_}
    if code is None:
        payload["result"] = result
    else:
        payload["error"] = {"code": code, "message": message}
    return JSONResponse(payload, headers=_NO_STORE)


def _tool_descriptions(audience: str, tools: dict) -> list[dict]:
    descriptions = []
    for name, (model, _, description, scope) in tools.items():
        scopes = [READ_SCOPE, WRITE_SCOPE] if scope == WRITE_SCOPE else [READ_SCOPE]
        schemes = [{"type": "oauth2", "scopes": [f"{audience}/{value}" for value in scopes]}]
        descriptions.append({
            "name": name, "description": description, "inputSchema": model.model_json_schema(),
            "annotations": {"readOnlyHint": scope == READ_SCOPE, "destructiveHint": False,
                            "idempotentHint": True, "openWorldHint": False},
            "securitySchemes": schemes, "_meta": {"securitySchemes": schemes},
        })
    return descriptions


@router.post(_MCP_PATH)
async def dot_mcp(request: Request):
    base, _, audience = _resource(request)
    tools = dict(_TOOLS)
    if get_config().connector_write_workspace_id:
        tools["sync_memory"] = _SYNC_TOOL
    if request.headers.get("origin") not in _ALLOWED_ORIGINS | {None}:
        raise HTTPException(status_code=403, detail="Origin not allowed")
    protocol = request.headers.get("mcp-protocol-version")
    if protocol and protocol not in _VERSIONS:
        raise HTTPException(status_code=400, detail="Unsupported MCP protocol version")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="Expected application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > (150_000 if "sync_memory" in tools else 24_576):
            raise HTTPException(status_code=413, detail="MCP request too large")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return _rpc(None, code=-32700, message="Parse error")
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return _rpc(None, code=-32600, message="Invalid request")
    id_ = payload.get("id")
    method = payload.get("method")
    params = payload.get("params", {})
    if isinstance(id_, bool) or not isinstance(id_, (int, str, type(None))) or not isinstance(method, str):
        return _rpc(None, code=-32600, message="Invalid request")
    if "id" not in payload:
        return Response(status_code=202)
    if not isinstance(params, dict):
        return _rpc(id_, code=-32602, message="Invalid params")
    if method == "initialize":
        requested = params.get("protocolVersion")
        return _rpc(id_, result={
            "protocolVersion": requested if requested in _VERSIONS else _VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "animus-read", "version": "1.0.0"},
        })
    if method == "ping":
        return _rpc(id_, result={})
    if method == "tools/list":
        return _rpc(id_, result={"tools": _tool_descriptions(audience, tools)})
    if method != "tools/call":
        return _rpc(id_, code=-32601, message="Method not found")

    name = params.get("name")
    if not isinstance(name, str) or name not in tools:
        return _rpc(id_, code=-32602, message="Unknown tool")
    model, operation, _, scope = tools[name]
    try:
        data = model.model_validate(params.get("arguments", {}))
    except ValidationError:
        return _rpc(id_, code=-32602, message="Invalid tool arguments")
    try:
        auth = await _authorize_connector(request, request.headers.get("authorization", ""),
                                          dot=True, scope=scope)
        result = await run_in_threadpool(operation, *auth, data)
    except HTTPException as exc:
        failure = {"isError": True, "content": [{"type": "text", "text": str(exc.detail)}]}
        if exc.status_code == 401:
            scopes = [READ_SCOPE, WRITE_SCOPE] if scope == WRITE_SCOPE else [READ_SCOPE]
            qualified = " ".join(f"{audience}/{value}" for value in scopes)
            challenge = f'Bearer resource_metadata="{base}{_METADATA_PATH}", scope="{qualified}"'
            failure["_meta"] = {"mcp/www_authenticate": [challenge]}
        return _rpc(id_, result=failure)

    rows = result["results"] if name == "search" else [result]
    for row in rows:
        row["url"] = f"{base}/admin/memories/{quote(row['id'], safe='')}"
    if name == "fetch":
        result["metadata"] = {
            key: result.pop(key) for key in ("workspace", "timestamp", "content_length", "offset", "next_offset")
        }
    return _rpc(id_, result={"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]})
