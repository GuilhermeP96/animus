"""MCP human authentication: Entra ID device-code flow.

The MCP server runs on the peer host and previously trusted whoever
executed the process. With multi-user, the human authenticates once
via device code; the refresh token is stored encrypted on the peer
host (Fernet, key file 0600 under the peer data dir) and **never**
sent to the hub. The hub only ever sees the ID token / access token
for the request being made.

No Entra ID configured -> :func:`current_user` returns ``None`` and
the MCP keeps its legacy local behaviour.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path

from ..config import AnimusConfig


def _key_file(config: AnimusConfig) -> Path:
    return config.data_dir / "mcp_token.key"


def _token_file(config: AnimusConfig) -> Path:
    return config.data_dir / "mcp_token.enc"


def _load_or_create_key(config: AnimusConfig) -> bytes:
    from cryptography.fernet import Fernet

    key_file = _key_file(config)
    if key_file.exists():
        return key_file.read_bytes()
    key = Fernet.generate_key()
    config.ensure_dirs()
    key_file.write_bytes(key)
    if os.name != "nt":
        key_file.chmod(0o600)
    return key


def store_tokens(config: AnimusConfig, tokens: dict) -> None:
    """Encrypt and store OIDC tokens on the peer host."""
    from cryptography.fernet import Fernet

    fernet = Fernet(_load_or_create_key(config))
    payload = json.dumps({
        "access_token": tokens.get("access_token", ""),
        "refresh_token": tokens.get("refresh_token", ""),
        "id_token": tokens.get("id_token", ""),
        "expires_at": tokens.get("expires_at", 0),
    }).encode()
    _token_file(config).write_bytes(fernet.encrypt(payload))
    if os.name != "nt":
        _token_file(config).chmod(0o600)


def load_tokens(config: AnimusConfig) -> dict | None:
    from cryptography.fernet import Fernet

    token_file = _token_file(config)
    key_file = _key_file(config)
    if not token_file.exists() or not key_file.exists():
        return None
    try:
        data = Fernet(key_file.read_bytes()).decrypt(token_file.read_bytes())
        return json.loads(data.decode())
    except Exception:
        return None


def clear_tokens(config: AnimusConfig) -> None:
    for path in (_token_file(config), _key_file(config)):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def device_login(config: AnimusConfig, *, timeout: int = 600) -> dict:
    """Run the Entra ID device-code flow interactively.

    Prints the user code + verification URL (the human completes it in
    a browser), polls until granted, stores the tokens encrypted and
    returns the validated ID-token claims.
    """
    from ..server.oidc import EntraOIDC

    oidc = EntraOIDC.from_env()
    started = oidc.device_code_start()
    print(f"To sign in, open {started['verification_uri']} and enter code: {started['user_code']}")
    tokens = oidc.device_code_poll(started["device_code"], timeout=timeout)
    claims = oidc.validate_id_token(tokens["id_token"])
    tokens["expires_at"] = claims.get("exp", 0)
    store_tokens(config, tokens)
    return claims


def current_user(config: AnimusConfig) -> dict | None:
    """Validate the stored ID token (if any) and return its claims.

    Returns ``None`` when Entra ID is not configured, when there is no
    stored login, or when the token is expired/invalid. Callers treat
    ``None`` as "legacy local mode".
    """
    from ..server.oidc import EntraOIDC

    if not EntraOIDC.configured():
        return None
    tokens = load_tokens(config)
    if not tokens or not tokens.get("id_token"):
        return None
    try:
        oidc = EntraOIDC.from_env()
        return oidc.validate_id_token(tokens["id_token"])
    except Exception:
        return None


def user_id_for_claims(claims: dict) -> str:
    """Stable user identifier for a set of ID-token claims."""
    subject = claims.get("sub", "")
    tenant = claims.get("tid", "")
    raw = f"{tenant}:{subject}".encode()
    return "entra:" + hashlib.sha256(raw).hexdigest()[:24]


def token_fingerprint(tokens: dict) -> str:
    """Non-sensitive fingerprint for logs (first 8 chars of the
    access-token hash). Never log a token itself."""
    token = tokens.get("access_token", "")
    return base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest())[:8].decode() if token else ""
