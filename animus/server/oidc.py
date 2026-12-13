"""Entra ID (Microsoft) OIDC authentication for Animus.

Single-tenant by default (``ANIMUS_ENTRA_TENANT_ID``); multi-tenant only
when the operator sets ``ANIMUS_ENTRA_TENANT_ID=common`` explicitly.

Flows:
* Humans (admin panel): authorization code + PKCE.
* MCP / CLI on a peer: device-code flow; the refresh token is stored
  encrypted on the peer host (see :mod:`animus.mcp.auth`) and never on
  the hub.
* Service (group sync): client credentials against Microsoft Graph.

Only stdlib + ``httpx`` + ``PyJWT`` (both already dependencies). No new
hard dependency. ID tokens are validated against the tenant JWKS with
issuer/audience checks; access tokens are never trusted for identity.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes

LOGIN_HOST = "login.microsoftonline.com"
GRAPH_HOST = "graph.microsoft.com"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def pkce_pair() -> tuple[str, str]:
    """Return ``(verifier, challenge)`` (S256)."""
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


class OIDCError(RuntimeError):
    """Raised when an Entra ID OIDC step fails (discovery, token, validation)."""


def entra_subject(tenant_id: str, object_id: str) -> str:
    """Canonical identity key for a tenant's immutable user object."""
    return f"{UUID(tenant_id)}:{UUID(object_id)}"


class EntraOIDC:
    """Minimal Entra ID OIDC client (single-tenant default)."""

    def __init__(self, tenant_id: str, client_id: str,
                 client_secret: str = "", redirect_uri: str = "", *,
                 certificate_file: Path | None = None, private_key_file: Path | None = None):
        if not tenant_id or not client_id:
            raise ValueError("Entra OIDC needs ANIMUS_ENTRA_TENANT_ID and ANIMUS_ENTRA_CLIENT_ID")
        self.tenant_id = tenant_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.certificate_file = certificate_file
        self.private_key_file = private_key_file
        self._discovery: dict | None = None
        self._jwks_cache: dict | None = None
        self._jwks_at: float = 0.0

    @classmethod
    def from_config(cls, config) -> "EntraOIDC":
        """Build from :class:`animus.config.AnimusConfig` fields."""
        return cls(
            tenant_id=str(UUID(config.entra_tenant_id)),
            client_id=config.entra_client_id,
            client_secret=config.entra_client_secret,
            redirect_uri=config.entra_redirect_uri,
            certificate_file=config.entra_client_certificate_file,
            private_key_file=config.entra_client_private_key_file,
        )

    @classmethod
    def from_env(cls) -> "EntraOIDC":
        return cls(
            tenant_id=os.environ.get("ANIMUS_ENTRA_TENANT_ID", ""),
            client_id=os.environ.get("ANIMUS_ENTRA_CLIENT_ID", ""),
            client_secret=os.environ.get("ANIMUS_ENTRA_CLIENT_SECRET", ""),
            redirect_uri=os.environ.get("ANIMUS_ENTRA_REDIRECT_URI", ""),
        )

    @classmethod
    def configured(cls) -> bool:
        return bool(os.environ.get("ANIMUS_ENTRA_TENANT_ID")
                    and os.environ.get("ANIMUS_ENTRA_CLIENT_ID"))

    # ── Discovery / JWKS ──

    def _discovery_doc(self) -> dict:
        if self._discovery is None:
            url = f"https://{LOGIN_HOST}/{self.tenant_id}/v2.0/.well-known/openid-configuration"
            with httpx.Client(timeout=10.0) as client:
                self._discovery = client.get(url).raise_for_status().json()
        return self._discovery

    def _jwks(self) -> dict:
        if self._jwks_cache is None or time.time() - self._jwks_at > 3600:
            jwks_uri = self._discovery_doc()["jwks_uri"]
            with httpx.Client(timeout=10.0) as client:
                self._jwks_cache = client.get(jwks_uri).raise_for_status().json()
            self._jwks_at = time.time()
        return self._jwks_cache

    def authorization_url(self, state: str, code_challenge: str, *, nonce: str,
                          scope: str = "openid profile email") -> str:
        doc = self._discovery_doc()
        from urllib.parse import urlencode

        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": scope,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return doc["authorization_endpoint"] + "?" + urlencode(params)

    def exchange_code(self, code: str, code_verifier: str) -> dict:
        doc = self._discovery_doc()
        endpoint = doc["token_endpoint"]
        data = {
            "client_id": self.client_id,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": code_verifier,
        }
        data.update(self._client_auth(endpoint))
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(endpoint, data=data)
            resp.raise_for_status()
            return resp.json()

    def _client_auth(self, endpoint: str) -> dict[str, str]:
        if self.certificate_file and self.private_key_file:
            cert = x509.load_pem_x509_certificate(self.certificate_file.read_bytes())
            now = int(time.time())
            assertion = jwt.encode(
                {"aud": endpoint, "iss": self.client_id, "sub": self.client_id,
                 "jti": str(uuid4()), "iat": now, "nbf": now, "exp": now + 300},
                self.private_key_file.read_bytes(),
                algorithm="PS256", headers={"x5t#S256": _b64url(cert.fingerprint(hashes.SHA256()))},
            )
            return {
                "client_assertion": assertion,
                "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            }
        return {"client_secret": self.client_secret}

    def validate_id_token(self, id_token: str) -> dict:
        """Validate signature (RS256, tenant JWKS), issuer and audience.
        Returns the claims (``sub``, ``tid``, ``preferred_username``, ...)."""
        return self._validate_token(id_token)

    def validate_connector_token(self, token: str, client_id: str,
                                 scope: str = "Animus.Workspace.Read") -> str:
        claims = self._validate_token(token)
        if (
            claims.get("ver") != "2.0"
            or claims.get("azp") != client_id
            or scope not in claims.get("scp", "").split()
            or claims.get("tid") != self.tenant_id
        ):
            raise OIDCError("Invalid connector token")
        return entra_subject(claims["tid"], claims["oid"])

    def _validate_token(self, token: str) -> dict:
        header = jwt.get_unverified_header(token)
        key = next((k for k in self._jwks()["keys"] if k["kid"] == header.get("kid")), None)
        if key is None:
            raise ValueError("unknown signing key for Entra ID token")
        public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(key))
        return jwt.decode(
            token,
            public_key,
            algorithms=["RS256"],
            audience=self.client_id,
            issuer=f"https://{LOGIN_HOST}/{self.tenant_id}/v2.0",
            options={"require": ["exp", "iat", "iss", "sub"]},
        )

    # ── Device-code flow (MCP / CLI) ──

    def device_code_start(self, scope: str = "openid profile email offline_access") -> dict:
        doc = self._discovery_doc()
        data = {"client_id": self.client_id, "scope": scope}
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(doc["device_authorization_endpoint"], data=data)
            resp.raise_for_status()
            return resp.json()

    def device_code_poll(self, device_code: str, interval: int = 5,
                         timeout: int = 600) -> dict:
        doc = self._discovery_doc()
        deadline = time.time() + timeout
        data = {
            "client_id": self.client_id,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": device_code,
        }
        with httpx.Client(timeout=10.0) as client:
            while time.time() < deadline:
                resp = client.post(doc["token_endpoint"], data=data)
                payload = resp.json()
                if resp.status_code == 200:
                    return payload
                if payload.get("error") == "authorization_pending":
                    time.sleep(interval)
                    continue
                if payload.get("error") == "slow_down":
                    interval += 5
                    time.sleep(interval)
                    continue
                raise ValueError(f"device-code flow failed: {payload.get('error')}")
        raise TimeoutError("device-code flow timed out")

    # ── Service: Graph group membership ──

    def client_credentials_token(self, scope: str = "https://graph.microsoft.com/.default") -> str:
        endpoint = self._discovery_doc()["token_endpoint"]
        data = {
            "client_id": self.client_id,
            "grant_type": "client_credentials",
            "scope": scope,
            **self._client_auth(endpoint),
        }
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(endpoint, data=data)
            resp.raise_for_status()
            return resp.json()["access_token"]

    def graph_users_by_email(self, email: str) -> list[dict]:
        """Resolve an exact mail address or sign-in name in this tenant."""
        value = email.replace("'", "''")
        with httpx.Client(timeout=10.0) as client:
            response = client.get(
                f"https://{GRAPH_HOST}/v1.0/users",
                headers={"Authorization": f"Bearer {self.client_credentials_token()}"},
                params={
                    "$filter": f"mail eq '{value}' or userPrincipalName eq '{value}'",
                    "$select": "id,mail,userPrincipalName,accountEnabled",
                    "$top": "2",
                },
            )
            response.raise_for_status()
            page = response.json()
            if page.get("@odata.nextLink"):
                raise OIDCError("Ambiguous Entra user")
            return page["value"]

    def graph_member_of(self, access_token: str, user_id: str) -> list[dict]:
        """Groups a user belongs to. Handles group overage: when a token
        carries ``hasgroups`` / ``_claim_names`` instead of the group list,
        Graph is the source of truth (the claim is just a pointer)."""
        headers = {"Authorization": f"Bearer {access_token}"}
        groups: list[dict] = []
        url = f"https://{GRAPH_HOST}/v1.0/users/{user_id}/memberOf"
        with httpx.Client(timeout=10.0) as client:
            while url:
                resp = client.get(url, headers=headers)
                resp.raise_for_status()
                page = resp.json()
                groups.extend(page.get("value", []))
                url = page.get("@odata.nextLink", "")
        return groups

    def graph_delta_groups(self, access_token: str) -> list[dict]:
        """Delta query for group membership changes (sync job)."""
        headers = {"Authorization": f"Bearer {access_token}"}
        url = f"https://{GRAPH_HOST}/v1.0/groups/delta"
        out: list[dict] = []
        with httpx.Client(timeout=10.0) as client:
            while url:
                resp = client.get(url, headers=headers)
                resp.raise_for_status()
                page = resp.json()
                out.extend(page.get("value", []))
                url = page.get("@odata.nextLink", "")
        return out
