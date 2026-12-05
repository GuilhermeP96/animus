"""Stateless Streamable HTTP MCP for the private, read-only ChatGPT connector."""

import json
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .app import get_config
from .connector_api import (
    ConnectorFetch, ConnectorSearch, _authorize_connector, _connector_settings,
    _fetch_for_subject, _search_for_subject,
)

router = APIRouter()
_MCP_PATH = "/mcp/dot"
_METADATA_PATH = "/.well-known/oauth-protected-resource/mcp/dot"
_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
_ALLOWED_ORIGINS = {"https://chatgpt.com", "https://www.chatgpt.com"}
_NO_STORE = {"Cache-Control": "private, no-store"}
_TOOLS = {
    "search": (ConnectorSearch, _search_for_subject,
               "Find short matching excerpts in authorized Animus workspaces."),
    "fetch": (ConnectorFetch, _fetch_for_subject,
              "Read original memory text by ID. Continue with next_offset when supplied."),
}


def _resource(request: Request) -> tuple[str, str, str]:
    tenant, audience, _, _ = _connector_settings(request, dot=True)
    url = urlsplit(get_config().entra_redirect_uri)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise HTTPException(status_code=404, detail="Connector unavailable")
    return f"https://{url.netloc}", tenant, f"api://{audience}/Animus.Workspace.Read"


@router.get("/.well-known/oauth-protected-resource")
@router.get(_METADATA_PATH)
async def oauth_resource_metadata(request: Request):
    base, tenant, scope = _resource(request)
    return {
        "resource": base + _MCP_PATH,
        "authorization_servers": [f"https://login.microsoftonline.com/{tenant}/v2.0"],
        "scopes_supported": [scope],
        "bearer_methods_supported": ["header"],
    }


def _rpc(id_, *, result=None, code=None, message=""):
    payload = {"jsonrpc": "2.0", "id": id_}
    if code is None:
        payload["result"] = result
    else:
        payload["error"] = {"code": code, "message": message}
    return JSONResponse(payload, headers=_NO_STORE)


def _tool_descriptions(scope: str) -> list[dict]:
    schemes = [{"type": "oauth2", "scopes": [scope]}]
    return [{
        "name": name, "description": description, "inputSchema": model.model_json_schema(),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        "securitySchemes": schemes, "_meta": {"securitySchemes": schemes},
    } for name, (model, _, description) in _TOOLS.items()]


@router.post(_MCP_PATH)
async def dot_mcp(request: Request):
    base, _, scope = _resource(request)
    if request.headers.get("origin") not in _ALLOWED_ORIGINS | {None}:
        raise HTTPException(status_code=403, detail="Origin not allowed")
    protocol = request.headers.get("mcp-protocol-version")
    if protocol and protocol not in _VERSIONS:
        raise HTTPException(status_code=400, detail="Unsupported MCP protocol version")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="Expected application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 24_576:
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
        return _rpc(id_, result={"tools": _tool_descriptions(scope)})
    if method != "tools/call":
        return _rpc(id_, code=-32601, message="Method not found")

    name = params.get("name")
    if not isinstance(name, str) or name not in _TOOLS:
        return _rpc(id_, code=-32602, message="Unknown tool")
    model, operation, _ = _TOOLS[name]
    try:
        data = model.model_validate(params.get("arguments", {}))
    except ValidationError:
        return _rpc(id_, code=-32602, message="Invalid tool arguments")
    try:
        auth = await _authorize_connector(request, request.headers.get("authorization", ""), dot=True)
        result = await run_in_threadpool(operation, *auth, data)
    except HTTPException as exc:
        failure = {"isError": True, "content": [{"type": "text", "text": str(exc.detail)}]}
        if exc.status_code == 401:
            challenge = f'Bearer resource_metadata="{base}{_METADATA_PATH}", scope="{scope}"'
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
